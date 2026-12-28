from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.domain.savings_rates import mexico_city_date
from mx_bank_monitor.ingestion import public_health
from mx_bank_monitor.ingestion.health_files import (
    HealthFilesError,
    download_health_files,
)
from mx_bank_monitor.ingestion.http import HttpArtifactClient
from mx_bank_monitor.ingestion.public_health import (
    REQUIRED_BANKS,
    URL_CNBV,
    PublicHealthError,
    build_payload,
    check_health_file,
    mark_small_bases,
    merge_with_current,
    validate_health_payload,
)
from mx_bank_monitor.persistence import public_health as public_health_persistence

REPO_ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
runner = CliRunner()


def _today() -> date:
    return mexico_city_date(datetime.now(UTC))


def _datum(
    period: str,
    value: str | None,
    *,
    estado: str = "calculado",
    publicado: str = "2026-11-15",
    fuente: str = "CNBV",
    url: str = URL_CNBV,
    **extra: object,
) -> dict[str, Any]:
    datum: dict[str, Any] = {
        "valor": value,
        "periodo": period,
        "estado": estado,
        "publicado": publicado,
        "fuente": fuente,
        "url": url,
    }
    if value is None:
        datum["motivo"] = extra.pop("motivo", "Sin dato en la CNBV")
    datum.update(extra)
    return datum


def _months(end: str, count: int = 13) -> list[str]:
    year, month, _ = (int(part) for part in end.split("-"))
    result = []
    for delta in range(-(count - 1), 1):
        index = year * 12 + (month - 1) + delta
        y, m = index // 12, index % 12 + 1
        import calendar

        result.append(f"{y:04d}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}")
    return result


def _baseline(
    *,
    generated: date | None = None,
    bank_count: int = 40,
    sofipo_count: int = 25,
    bank_capital_end: str = "2026-10-31",
    sofipo_capital_end: str = "2026-10-31",
    bank_morosidad_end: str = "2026-09-30",
    sofipo_morosidad_end: str = "2026-09-30",
) -> dict[str, Any]:
    generated_date = _today() if generated is None else generated
    institutions: list[dict[str, Any]] = []
    history: dict[str, dict[str, list[dict[str, Any]]]] = {}
    required = sorted(REQUIRED_BANKS)
    bank_ids = list(required)
    index = 0
    while len(bank_ids) < bank_count:
        bank_ids.append(f"banco_{index:03d}")
        index += 1
    for bank_index, bank_id in enumerate(bank_ids):
        icap = "12.00" if bank_id in REQUIRED_BANKS and bank_index % 2 else "15.00"
        imor = "2.00" if bank_index % 3 else "2.50"
        roa = "1.50"
        roe = "15.00"
        institutions.append(
            {
                "id": bank_id,
                "tipo": "banco",
                "nombre": f"Banco {bank_id}",
                "nombre_cnbv": f"Banco {bank_id}",
                "nombre_legal": None,
                "capital": _datum(
                    bank_capital_end,
                    icap,
                    estado="verified_two_files",
                    archivo="ICAP_BM_202610.pdf",
                    nota=False,
                ),
                "categoria": "I",
                "morosidad": _datum(
                    bank_morosidad_end,
                    imor,
                    calculo="Cartera vencida entre cartera total, en porcentaje.",
                ),
                "roa": _datum(
                    bank_morosidad_end,
                    roa,
                    calculo=(
                        "Ganancia de los últimos 12 meses entre el promedio de sus "
                        "activos, en porcentaje."
                    ),
                ),
                "roe": _datum(
                    bank_morosidad_end,
                    roe,
                    calculo=(
                        "Ganancia de los últimos 12 meses entre el promedio de su "
                        "capital contable, en porcentaje."
                    ),
                ),
                "utilidad": None,
            }
        )
        history[bank_id] = {
            "capital": [
                {"periodo": period, "valor": icap, "estado": "verified_two_files"}
                for period in _months(bank_capital_end)
            ],
            "morosidad": [
                {"periodo": period, "valor": imor, "estado": "calculado"}
                for period in _months(bank_morosidad_end)
            ],
        }
    for sofipo_index in range(sofipo_count):
        code = f"027{sofipo_index + 1:03d}"
        inst_id = f"sofipo-{code}"
        institutions.append(
            {
                "id": inst_id,
                "tipo": "sofipo",
                "nombre": f"Sofipo {code}",
                "nombre_cnbv": f"Sofipo {code}",
                "nombre_legal": None,
                "capital": _datum(
                    sofipo_capital_end,
                    "150.00",
                    estado="verified",
                    archivo="ICAP_SOFIPOS_202610.pdf",
                    nota=False,
                ),
                "categoria": "1",
                "morosidad": _datum(
                    sofipo_morosidad_end,
                    "3.00",
                    calculo=(
                        "Cartera vencida entre cartera total. Cálculo nuestro con datos de la CNBV"
                    ),
                ),
                "roa": None,
                "roe": None,
                "utilidad": _datum(
                    "2025-12-31",
                    "1000.00",
                    estado="verified",
                    archivo="SH_Sofipos.xlsm",
                ),
            }
        )
        history[inst_id] = {
            "capital": [
                {"periodo": period, "valor": "12000000.00", "estado": "verified"}
                for period in _months(sofipo_capital_end)
            ],
            "morosidad": [
                {"periodo": period, "valor": "3.00", "estado": "calculado"}
                for period in _months(sofipo_morosidad_end)
            ],
        }
    institutions.sort(key=lambda item: item["id"])
    return {
        "version": 1,
        "generado": generated_date.isoformat(),
        "instituciones": institutions,
        "historia": {key: history[key] for key in sorted(history)},
        "arrastradas": [],
        "avisos": [],
    }


def _write_json(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


class _BytesStream(httpx.SyncByteStream):
    def __init__(self, content: bytes) -> None:
        self._content = content

    def __iter__(self):
        yield self._content


def _response(status: int, content: bytes, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        status,
        headers=headers,
        stream=_BytesStream(content),
    )


def _http_client(handler: Any) -> HttpArtifactClient:
    return HttpArtifactClient(
        transport=httpx.MockTransport(handler),
        sleeper=lambda _delay: None,
    )


def test_download_health_files_happy_path_and_not_available(tmp_path: Path) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        requested.append(name)
        if name == "ICAP_BM_202612.pdf" or name == "ICAP_SOFIPOS_202612.pdf":
            return _response(200, b"%PDF-1.7\n")
        if name == "SH_Sofipos.xlsm":
            return _response(200, b"PK\x03\x04xlsm")
        return _response(404, b"missing")

    sleeps: list[float] = []
    with _http_client(handler) as client:
        records = download_health_files(
            tmp_path,
            months=1,
            today=date(2026, 12, 28),
            client=client,
            sleeper=sleeps.append,
        )
    assert requested == [
        "ICAP_BM_202612.pdf",
        "BE_BM_202612.xlsx",
        "BE BM 202612.xlsx",
        "ICAP_SOFIPOS_202612.pdf",
        "SH_Sofipos.xlsm",
    ]
    assert sleeps == [1.0, 1.0, 1.0, 1.0]
    assert (tmp_path / "banks" / "ICAP_BM_202612.pdf").read_bytes().startswith(b"%PDF")
    assert not (tmp_path / "banks" / "BE_BM_202612.xlsx").exists()
    assert (tmp_path / "sofipos" / "ICAP_SOFIPOS_202612.pdf").is_file()
    assert (tmp_path / "sofipos" / "SH_Sofipos.xlsm").is_file()
    by_name = {record.filename: record for record in records}
    assert by_name["ICAP_BM_202612.pdf"].status == "found"
    assert by_name["BE_BM_202612.xlsx"].status == "not available"
    assert by_name["BE_BM_202612.xlsx"].size_bytes is None


def test_download_health_files_old_month_without_bank_file_fails(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _response(404, b"missing")

    with _http_client(handler) as client, pytest.raises(HealthFilesError, match="202608"):
        download_health_files(
            tmp_path,
            months=5,
            today=date(2026, 12, 28),
            client=client,
            sleeper=lambda _delay: None,
        )


def test_download_health_files_rejects_wrong_magic_and_http_error(tmp_path: Path) -> None:
    def bad_magic(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("ICAP_BM_202612.pdf"):
            return _response(200, b"<html>not a pdf</html>")
        return _response(404, b"missing")

    with _http_client(bad_magic) as client, pytest.raises(HealthFilesError, match="magic"):
        download_health_files(
            tmp_path / "one",
            months=1,
            today=date(2026, 12, 28),
            client=client,
            sleeper=lambda _delay: None,
        )
    assert not (tmp_path / "one" / "banks" / "ICAP_BM_202612.pdf").exists()

    def server_error(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("BE_BM_202612.xlsx"):
            return _response(503, b"down")
        return _response(404, b"missing")

    with (
        _http_client(server_error) as client,
        pytest.raises(HealthFilesError, match=r"BE_BM_202612\.xlsx"),
    ):
        download_health_files(
            tmp_path / "two",
            months=1,
            today=date(2026, 12, 28),
            client=client,
            sleeper=lambda _delay: None,
        )


def test_download_health_files_workbook_size_limit(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("SH_Sofipos.xlsm"):
            return _response(
                200,
                b"PK\x03\x04",
                headers={"content-length": str(120 * 1024 * 1024 + 1)},
            )
        return _response(404, b"missing")

    with (
        _http_client(handler) as client,
        pytest.raises(HealthFilesError, match=r"SH_Sofipos\.xlsm"),
    ):
        download_health_files(
            tmp_path,
            months=1,
            today=date(2026, 12, 28),
            client=client,
            sleeper=lambda _delay: None,
        )


def test_download_health_files_cli_prints_table(tmp_path: Path, monkeypatch) -> None:
    records = download_health_files(
        tmp_path,
        months=1,
        today=date(2026, 12, 28),
        client=_http_client(lambda _request: _response(404, b"")),
        sleeper=lambda _delay: None,
    )
    monkeypatch.setattr(cli, "download_health_files", lambda _output, months: records)
    result = runner.invoke(
        cli.app, ["download-health-files", "--output", str(tmp_path), "--months", "1"]
    )
    assert result.exit_code == 0, result.output
    assert "ICAP_BM_202612.pdf" in result.output
    assert "not available" in result.output


def test_build_payload_port_and_mark_small_bases() -> None:
    metrics_rows = [
        {
            "metric_code": "delinquency_ratio",
            "institution_code": "bbva_mexico",
            "institution_label": "BBVA México",
            "period_end": "2026-09-30",
            "metric_value": Decimal("0.025"),
            "published_at": datetime(2026, 10, 15, 18, 0, tzinfo=UTC),
        },
        {
            "metric_code": "return_on_assets",
            "institution_code": "bbva_mexico",
            "institution_label": "BBVA México",
            "period_end": "2026-09-30",
            "metric_value": Decimal("0.015"),
            "published_at": datetime(2026, 10, 15, 18, 0, tzinfo=UTC),
        },
        {
            "metric_code": "return_on_equity",
            "institution_code": "bbva_mexico",
            "institution_label": "BBVA México",
            "period_end": "2026-09-30",
            "metric_value": Decimal("0.15"),
            "published_at": datetime(2026, 10, 15, 18, 0, tzinfo=UTC),
        },
    ]
    official_rows = [
        {
            "indicator_code": "bank_icap",
            "subject_code": "bbva_mexico",
            "subject_label": "BBVA México 2/",
            "period_end": "2026-10-31",
            "indicator_value": Decimal("12.345"),
            "unit_code": "percent",
            "verification_status": "verified_two_files",
            "status_reason": None,
            "category": "I",
            "sources": [{"file_name": "ICAP_BM_202610.pdf"}],
            "published_at": datetime(2026, 11, 10, 15, 0, tzinfo=UTC),
        },
        {
            "indicator_code": "sofipo_nicap",
            "subject_code": "027001",
            "subject_label": "Alfa",
            "period_end": "2026-10-31",
            "indicator_value": Decimal("150.555"),
            "unit_code": "percent",
            "verification_status": "verified",
            "status_reason": None,
            "category": "1",
            "sources": [{"file_name": "ICAP_SOFIPOS_202610.pdf"}],
            "published_at": datetime(2026, 11, 10, 15, 0, tzinfo=UTC),
        },
        {
            "indicator_code": "sofipo_performing_loans",
            "subject_code": "027001",
            "subject_label": "Alfa",
            "period_end": "2026-09-30",
            "indicator_value": Decimal("80"),
            "unit_code": "MXN",
            "verification_status": "verified",
            "status_reason": None,
            "category": None,
            "sources": [{"file_name": "SH_Sofipos.xlsm"}],
            "published_at": datetime(2026, 10, 15, 15, 0, tzinfo=UTC),
        },
        {
            "indicator_code": "sofipo_past_due_loans",
            "subject_code": "027001",
            "subject_label": "Alfa",
            "period_end": "2026-09-30",
            "indicator_value": Decimal("20"),
            "unit_code": "MXN",
            "verification_status": "verified",
            "status_reason": None,
            "category": None,
            "sources": [{"file_name": "SH_Sofipos.xlsm"}],
            "published_at": datetime(2026, 10, 15, 15, 0, tzinfo=UTC),
        },
        {
            "indicator_code": "sofipo_net_income_ytd",
            "subject_code": "027001",
            "subject_label": "Alfa",
            "period_end": "2025-12-31",
            "indicator_value": Decimal("1234.565"),
            "unit_code": "MXN",
            "verification_status": "verified",
            "status_reason": None,
            "category": None,
            "sources": [{"file_name": "SH_Sofipos.xlsm"}],
            "published_at": datetime(2026, 1, 15, 15, 0, tzinfo=UTC),
        },
    ]
    payload = build_payload(metrics_rows, official_rows, generated_on=date(2026, 12, 28))
    validate_health_payload(payload)
    assert list(payload) == [
        "version",
        "generado",
        "instituciones",
        "historia",
        "arrastradas",
        "avisos",
    ]
    assert payload["generado"] == "2026-12-28"
    by_id = {item["id"]: item for item in payload["instituciones"]}
    bank = by_id["bbva_mexico"]
    assert bank["nombre"] == "BBVA México"
    assert bank["nombre_cnbv"] == "BBVA México"
    assert bank["capital"]["valor"] == "12.35"
    assert bank["capital"]["archivo"] == "ICAP_BM_202610.pdf"
    assert bank["capital"]["publicado"] == "2026-11-10"
    assert bank["morosidad"]["valor"] == "2.50"
    assert bank["roa"]["valor"] == "1.50"
    assert bank["roe"]["valor"] == "15.00"
    assert bank["utilidad"] is None
    assert len(payload["historia"]["bbva_mexico"]["capital"]) == 13
    assert len(payload["historia"]["bbva_mexico"]["morosidad"]) == 13
    sofipo = by_id["sofipo-027001"]
    assert sofipo["capital"]["valor"] == "150.56"
    assert sofipo["morosidad"]["valor"] == "20.00"
    assert sofipo["utilidad"]["valor"] == "1234.57"
    assert sofipo["morosidad"]["calculo"] == (
        "Cartera vencida entre cartera total. Cálculo nuestro con datos de la CNBV"
    )

    rows = [
        {
            "metric_code": "delinquency_ratio",
            "institution_code": "small",
            "period_end": "2026-09-30",
            "metric_value": Decimal("0.05"),
        },
        {
            "metric_code": "delinquency_ratio",
            "institution_code": "big",
            "period_end": "2026-09-30",
            "metric_value": Decimal("0.05"),
        },
    ]
    bases = [
        {
            "metric_code": "delinquency_ratio",
            "institution_code": "small",
            "period_end": "2026-09-30",
            "inputs": [
                {"role": "stage_3", "value": "100000000", "unit_code": "MXN"},
                {"role": "stages_1_2", "value": "100000000", "unit_code": "MXN"},
            ],
        },
        {
            "metric_code": "delinquency_ratio",
            "institution_code": "big",
            "period_end": "2026-09-30",
            "inputs": [
                {"role": "stage_3", "value": "200000000", "unit_code": "MXN"},
                {"role": "stages_1_2", "value": "200000000", "unit_code": "MXN"},
            ],
        },
    ]
    marked = {row["institution_code"]: row for row in mark_small_bases(rows, bases)}
    assert marked["small"]["base_chica"] is True
    assert marked["big"]["base_chica"] is False


def _extra_institution(inst_id: str, capital_period: str) -> tuple[dict[str, Any], dict[str, Any]]:
    inst = {
        "id": inst_id,
        "tipo": "banco",
        "nombre": f"Extra {inst_id}",
        "nombre_cnbv": f"Extra {inst_id}",
        "nombre_legal": None,
        "capital": _datum(capital_period, "15.00", estado="verified_two_files", nota=False),
        "categoria": "I",
        "morosidad": _datum("2026-09-30", "2.00"),
        "roa": _datum("2026-09-30", "1.50"),
        "roe": _datum("2026-09-30", "15.00"),
        "utilidad": None,
    }
    hist = {
        "capital": [{"periodo": capital_period, "valor": "15.00", "estado": "verified_two_files"}],
        "morosidad": [{"periodo": "2026-09-30", "valor": "2.00", "estado": "calculado"}],
    }
    return inst, hist


def test_merge_keeps_published_date_carries_and_drops() -> None:
    today = _today()
    current = _baseline(generated=today)
    new = copy.deepcopy(current)
    new["generado"] = today.isoformat()
    new["instituciones"][0]["morosidad"]["publicado"] = "2026-12-20"
    assert (
        new["instituciones"][0]["morosidad"]["publicado"]
        != current["instituciones"][0]["morosidad"]["publicado"]
    )

    active_inst, active_hist = _extra_institution("arrastrado", "2026-09-30")
    gone_inst, gone_hist = _extra_institution("retirado", "2026-06-30")
    current["instituciones"].extend([active_inst, gone_inst])
    current["historia"]["arrastrado"] = active_hist
    current["historia"]["retirado"] = gone_hist

    merged, changes = merge_with_current(new, current, detectado=today)
    by_id = {item["id"]: item for item in merged["instituciones"]}
    first_id = current["instituciones"][0]["id"]
    assert (
        by_id[first_id]["morosidad"]["publicado"]
        == current["instituciones"][0]["morosidad"]["publicado"]
    )
    assert "arrastrado" in by_id
    assert "arrastrado" in merged["historia"]
    assert "retirado" not in by_id
    assert "retirado" not in merged["historia"]
    assert merged["arrastradas"] == ["arrastrado"]
    assert changes == []
    validate_health_payload(merged)


def test_merge_holds_large_single_file_bank_capital_jump() -> None:
    today = _today()
    current = _baseline(generated=today)
    new = copy.deepcopy(current)
    bbva = next(item for item in new["instituciones"] if item["id"] == "bbva_mexico")
    old_capital = copy.deepcopy(bbva["capital"])
    _set_capital(new, "bbva_mexico", "40.00", "single_file")
    merged, changes = merge_with_current(new, current, detectado=today)
    merged_bbva = next(item for item in merged["instituciones"] if item["id"] == "bbva_mexico")
    assert merged_bbva["capital"]["valor"] == old_capital["valor"]
    assert merged_bbva["capital"]["estado"] == old_capital["estado"]
    assert merged["avisos"]
    assert "bbva_mexico" in merged["avisos"][0]
    assert "un solo archivo" in merged["avisos"][0]
    assert not any(change["campo"] == "capital" for change in changes)

    old_value = Decimal(str(old_capital["valor"]))
    for value, should_hold in (
        (format(old_value + Decimal("5"), ".2f"), False),
        (format(old_value * Decimal("1.5"), ".2f"), False),
        (format(old_value * Decimal("1.51"), ".2f"), True),
        ("40.00", True),
    ):
        small_change = copy.deepcopy(current)
        _set_capital(small_change, "bbva_mexico", value, "single_file")
        result, _ = merge_with_current(small_change, current, detectado=today)
        result_item = next(inst for inst in result["instituciones"] if inst["id"] == "bbva_mexico")
        if should_hold:
            assert result_item["capital"]["valor"] != value
        else:
            assert result_item["capital"]["valor"] == value


def test_merge_makes_change_records_without_blocking_corrections(tmp_path: Path) -> None:
    today = _today()
    current = _baseline(generated=today)
    new = copy.deepcopy(current)
    bbva = next(item for item in new["instituciones"] if item["id"] == "bbva_mexico")
    old_value = bbva["capital"]["valor"]
    bbva["capital"]["valor"] = "16.00"
    history_entries = new["historia"]["bbva_mexico"]["capital"]
    history_entries[-1]["valor"] = "16.00"
    history_entries[-2]["valor"] = "16.50"
    merged, changes = merge_with_current(new, current, detectado=today)
    assert any(
        change["id"] == "bbva_mexico"
        and change["campo"] == "capital"
        and change["periodo"] == bbva["capital"]["periodo"]
        and change["antes"] == old_value
        and change["ahora"] == "16.00"
        for change in changes
    )
    assert any(
        change["periodo"] == history_entries[-2]["periodo"]
        and change["antes"] == old_value
        and change["ahora"] == "16.50"
        for change in changes
    )
    assert all(change["detectado"] == today.isoformat() for change in changes)
    validate_health_payload(merged)
    current_path = _write_json(tmp_path / "current.json", current)
    new_path = _write_json(tmp_path / "new.json", merged)
    check_health_file(new_path, current_path, today=today)


def test_check_public_data_salud_accepts_valid_baseline(tmp_path: Path) -> None:
    payload = _baseline()
    path = _write_json(tmp_path / "salud.json", payload)
    result = runner.invoke(cli.app, ["check-public-data", "--kind", "salud", "--new", str(path)])
    assert result.exit_code == 0, result.output
    assert "passed" in result.output


@pytest.mark.parametrize(
    ("mutation", "fragment"),
    [
        (lambda p: p.__setitem__("extra", 1), "invalid keys"),
        (lambda p: p["instituciones"][0].__setitem__("extra", 1), "invalid keys"),
        (lambda p: p["instituciones"][0].__setitem__("nombre", "x" * 600), "too long"),
        (lambda p: p.__setitem__("generado", "2026-13-99"), "invalid ISO date"),
        (lambda p: p["instituciones"][0]["capital"].__setitem__("valor", 15.0), "decimal"),
        (
            lambda p: p["instituciones"][0]["capital"].__setitem__("valor", "NaN"),
            "decimal",
        ),
        (lambda p: p["instituciones"][0].__setitem__("morosidad", "bad"), "object"),
    ],
)
def test_check_public_data_salud_rejects_broken_contract(
    tmp_path: Path, mutation: Any, fragment: str
) -> None:
    payload = _baseline()
    mutation(payload)
    path = _write_json(tmp_path / "new.json", payload)
    result = runner.invoke(cli.app, ["check-public-data", "--kind", "salud", "--new", str(path)])
    assert result.exit_code == 1
    assert fragment in result.output


def test_check_public_data_salud_rejects_duplicate_nan_symlink_and_size(
    tmp_path: Path,
) -> None:
    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text('{"version": 1, "version": 1}\n', encoding="utf-8")
    result = runner.invoke(
        cli.app, ["check-public-data", "--kind", "salud", "--new", str(duplicate)]
    )
    assert result.exit_code == 1
    assert "duplicate" in result.output

    nan = tmp_path / "nan.json"
    nan.write_text('{"version": NaN}\n', encoding="utf-8")
    result = runner.invoke(cli.app, ["check-public-data", "--kind", "salud", "--new", str(nan)])
    assert result.exit_code == 1
    assert "non-finite" in result.output

    valid = _write_json(tmp_path / "valid.json", _baseline())
    oversized = tmp_path / "oversized.json"
    oversized.write_bytes(valid.read_bytes() + b" " * 1_000_000)
    result = runner.invoke(
        cli.app, ["check-public-data", "--kind", "salud", "--new", str(oversized)]
    )
    assert result.exit_code == 1
    assert "1 MB" in result.output

    link = tmp_path / "link.json"
    try:
        link.symlink_to(valid)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")
    result = runner.invoke(cli.app, ["check-public-data", "--kind", "salud", "--new", str(link)])
    assert result.exit_code == 1
    assert "symlink" in result.output


@pytest.mark.parametrize("kind", ["banco", "sofipo"])
def test_check_public_data_salud_rejects_older_month_per_kind(tmp_path: Path, kind: str) -> None:
    current = _baseline()
    if kind == "banco":
        new = _baseline(bank_capital_end="2026-09-30")
    else:
        new = _baseline(sofipo_capital_end="2026-09-30")
    current_path = _write_json(tmp_path / "current.json", current)
    new_path = _write_json(tmp_path / "new.json", new)
    result = runner.invoke(
        cli.app,
        [
            "check-public-data",
            "--kind",
            "salud",
            "--new",
            str(new_path),
            "--current",
            str(current_path),
        ],
    )
    assert result.exit_code == 1
    assert "older" in result.output


def test_check_public_data_salud_rejects_older_delinquency_month(tmp_path: Path) -> None:
    current = _baseline()
    new = _baseline(bank_morosidad_end="2026-08-31", sofipo_morosidad_end="2026-08-31")
    current_path = _write_json(tmp_path / "current.json", current)
    new_path = _write_json(tmp_path / "new.json", new)
    result = runner.invoke(
        cli.app,
        [
            "check-public-data",
            "--kind",
            "salud",
            "--new",
            str(new_path),
            "--current",
            str(current_path),
        ],
    )
    assert result.exit_code == 1
    assert "older" in result.output
    assert "delinquency" in result.output


def test_check_public_data_salud_rejects_small_counts_and_missing(
    tmp_path: Path,
) -> None:
    few_banks = _write_json(tmp_path / "few-banks.json", _baseline(bank_count=39))
    result = runner.invoke(
        cli.app, ["check-public-data", "--kind", "salud", "--new", str(few_banks)]
    )
    assert result.exit_code == 1
    assert "at least 40 banks" in result.output

    few_sofipos = _write_json(tmp_path / "few-sofipos.json", _baseline(sofipo_count=24))
    result = runner.invoke(
        cli.app, ["check-public-data", "--kind", "salud", "--new", str(few_sofipos)]
    )
    assert result.exit_code == 1
    assert "at least 25 SOFIPOs" in result.output

    current = _baseline()
    current_path = _write_json(tmp_path / "current.json", current)

    missing_banks = copy.deepcopy(current)
    renamed = 0
    for inst in missing_banks["instituciones"]:
        if inst["tipo"] != "banco" or inst["id"] in REQUIRED_BANKS or renamed >= 3:
            continue
        old_id = inst["id"]
        new_id = f"fresh_bank_{renamed}"
        inst["id"] = new_id
        inst["nombre"] = f"Fresh {renamed}"
        inst["nombre_cnbv"] = f"Fresh {renamed}"
        missing_banks["historia"][new_id] = missing_banks["historia"].pop(old_id)
        renamed += 1
    missing_bank_path = _write_json(tmp_path / "missing-banks.json", missing_banks)
    result = runner.invoke(
        cli.app,
        [
            "check-public-data",
            "--kind",
            "salud",
            "--new",
            str(missing_bank_path),
            "--current",
            str(current_path),
        ],
    )
    assert result.exit_code == 1
    assert "3 banks are missing" in result.output

    missing_sofipos = copy.deepcopy(current)
    renamed = 0
    for inst in missing_sofipos["instituciones"]:
        if inst["tipo"] != "sofipo" or renamed >= 4:
            continue
        old_id = inst["id"]
        new_id = f"sofipo-fresh_{renamed}"
        inst["id"] = new_id
        inst["nombre"] = f"Fresh {renamed}"
        inst["nombre_cnbv"] = f"Fresh {renamed}"
        missing_sofipos["historia"][new_id] = missing_sofipos["historia"].pop(old_id)
        renamed += 1
    missing_sofipo_path = _write_json(tmp_path / "missing-sofipos.json", missing_sofipos)
    result = runner.invoke(
        cli.app,
        [
            "check-public-data",
            "--kind",
            "salud",
            "--new",
            str(missing_sofipo_path),
            "--current",
            str(current_path),
        ],
    )
    assert result.exit_code == 1
    assert "4 SOFIPOs are missing" in result.output


@pytest.mark.parametrize("field", ["capital", "morosidad"])
def test_check_public_data_salud_rejects_required_bank_without_value(
    tmp_path: Path, field: str
) -> None:
    payload = _baseline()
    bank = next(item for item in payload["instituciones"] if item["id"] == "bbva_mexico")
    bank[field]["valor"] = None
    bank[field]["motivo"] = "Sin dato en la CNBV"
    path = _write_json(tmp_path / "new.json", payload)
    result = runner.invoke(cli.app, ["check-public-data", "--kind", "salud", "--new", str(path)])
    assert result.exit_code == 1
    assert "bbva_mexico" in result.output
    assert "capital" in result.output or "delinquency" in result.output


def test_check_public_data_salud_rejects_ranges_null_share_and_revisions(
    tmp_path: Path,
) -> None:
    expired = _baseline()
    bank = next(item for item in expired["instituciones"] if item["id"] == "bbva_mexico")
    bank["capital"]["valor"] = "2001.00"
    path = _write_json(tmp_path / "icap.json", expired)
    result = runner.invoke(cli.app, ["check-public-data", "--kind", "salud", "--new", str(path)])
    assert result.exit_code == 1
    assert "ICAP" in result.output

    imor = _baseline()
    bank = next(item for item in imor["instituciones"] if item["id"] == "bbva_mexico")
    bank["morosidad"]["valor"] = "-0.01"
    path = _write_json(tmp_path / "imor.json", imor)
    result = runner.invoke(cli.app, ["check-public-data", "--kind", "salud", "--new", str(path)])
    assert result.exit_code == 1
    assert "IMOR" in result.output

    current = _baseline()
    nulls = copy.deepcopy(current)
    changed = 0
    for inst in nulls["instituciones"]:
        if inst["id"] in REQUIRED_BANKS or changed >= 14:
            continue
        for field in ("capital",):
            inst[field]["valor"] = None
            inst[field]["motivo"] = "Sin dato en la CNBV"
            period = inst[field]["periodo"]
            for entry in nulls["historia"][inst["id"]][field]:
                if entry["periodo"] == period:
                    entry["valor"] = None
        changed += 1
    current_path = _write_json(tmp_path / "current.json", current)
    null_path = _write_json(tmp_path / "nulls.json", nulls)
    result = runner.invoke(
        cli.app,
        [
            "check-public-data",
            "--kind",
            "salud",
            "--new",
            str(null_path),
            "--current",
            str(current_path),
        ],
    )
    assert result.exit_code == 1
    assert "would be lost" in result.output

    revised = copy.deepcopy(current)
    revisions = 0
    for inst in revised["instituciones"]:
        if revisions >= 500:
            break
        for field in ("capital", "morosidad"):
            entries = revised["historia"][inst["id"]][field]
            for entry in entries[:-1]:
                if revisions >= 500:
                    break
                entry["valor"] = "1.00" if field == "morosidad" else "10.00"
                revisions += 1
    revised_path = _write_json(tmp_path / "revised.json", revised)
    result = runner.invoke(
        cli.app,
        [
            "check-public-data",
            "--kind",
            "salud",
            "--new",
            str(revised_path),
            "--current",
            str(current_path),
        ],
    )
    assert result.exit_code == 1
    assert "revised" in result.output
    accepted = runner.invoke(
        cli.app,
        [
            "check-public-data",
            "--kind",
            "salud",
            "--new",
            str(revised_path),
            "--current",
            str(current_path),
            "--accept-revisions",
        ],
    )
    assert accepted.exit_code == 0, accepted.output


def _add_new_bank_month(
    payload: dict[str, Any], *, field: str, new_period: str, new_value: str
) -> None:
    for inst in payload["instituciones"]:
        if inst["tipo"] != "banco":
            continue
        entries = payload["historia"][inst["id"]][field]
        entries.append(
            {
                "periodo": new_period,
                "valor": new_value,
                "estado": "verificado",
            }
        )
        del entries[0]
        inst[field]["periodo"] = new_period
        inst[field]["valor"] = new_value


def test_check_public_data_salud_rejects_large_median_change_for_new_month(
    tmp_path: Path,
) -> None:
    current = _baseline()
    current_path = _write_json(tmp_path / "current.json", current)

    icap = copy.deepcopy(current)
    _add_new_bank_month(icap, field="capital", new_period="2026-11-30", new_value="25.00")
    icap_path = _write_json(tmp_path / "icap-new-month.json", icap)
    result = runner.invoke(
        cli.app,
        [
            "check-public-data",
            "--kind",
            "salud",
            "--new",
            str(icap_path),
            "--current",
            str(current_path),
        ],
    )
    assert result.exit_code == 1
    assert "median absolute change of bank ICAP" in result.output

    imor = copy.deepcopy(current)
    _add_new_bank_month(imor, field="morosidad", new_period="2026-10-31", new_value="6.00")
    imor_path = _write_json(tmp_path / "imor-new-month.json", imor)
    result = runner.invoke(
        cli.app,
        [
            "check-public-data",
            "--kind",
            "salud",
            "--new",
            str(imor_path),
            "--current",
            str(current_path),
        ],
    )
    assert result.exit_code == 1
    assert "median absolute change of bank IMOR" in result.output


def test_check_public_data_salud_writes_changes_output(tmp_path: Path) -> None:
    current = _baseline()
    new = copy.deepcopy(current)
    bank = next(item for item in new["instituciones"] if item["id"] == "bbva_mexico")
    old_value = bank["capital"]["valor"]
    bank["capital"]["valor"] = "16.00"
    current_path = _write_json(tmp_path / "current.json", current)
    new_path = _write_json(tmp_path / "new.json", new)
    changes_path = tmp_path / "changes.json"
    result = runner.invoke(
        cli.app,
        [
            "check-public-data",
            "--kind",
            "salud",
            "--new",
            str(new_path),
            "--current",
            str(current_path),
            "--changes-output",
            str(changes_path),
        ],
    )
    assert result.exit_code == 0, result.output
    changes = json.loads(changes_path.read_text(encoding="utf-8"))
    assert changes == [
        {
            "detectado": current["generado"],
            "id": "bbva_mexico",
            "campo": "capital",
            "periodo": bank["capital"]["periodo"],
            "antes": old_value,
            "ahora": "16.00",
        }
    ]


class _FakeCursor:
    def __init__(self, owner: _FakeConnection) -> None:
        self.owner = owner
        self.key = ""

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, _params: object = None) -> None:
        if "official_indicators_v1" in sql:
            self.key = "official"
        elif "inputs" in sql:
            self.key = "bases"
        else:
            self.key = "metrics"

    def fetchall(self) -> list[tuple[object, ...]]:
        return self.owner.rows[self.key]


class _FakeConnection:
    def __init__(self, rows: dict[str, list[tuple[object, ...]]]) -> None:
        self.rows = rows

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)


def test_persistence_reads_tables_and_marks_small_bases() -> None:
    published = datetime(2026, 10, 15, 18, 0, tzinfo=UTC)
    connection = _FakeConnection(
        {
            "metrics": [
                (
                    "delinquency_ratio",
                    "bbva_mexico",
                    "BBVA México",
                    date(2026, 9, 30),
                    Decimal("0.025"),
                    published,
                )
            ],
            "bases": [
                (
                    "delinquency_ratio",
                    "bbva_mexico",
                    date(2026, 9, 30),
                    [
                        {"role": "stage_3", "value": "100", "unit_code": "MXN"},
                        {"role": "stages_1_2", "value": "100", "unit_code": "MXN"},
                    ],
                )
            ],
            "official": [
                (
                    "bank_icap",
                    "bbva_mexico",
                    "BBVA México",
                    date(2026, 10, 31),
                    Decimal("12.50"),
                    "percent",
                    "verified_two_files",
                    None,
                    "I",
                    [{"file_name": "ICAP_BM_202610.pdf"}],
                    published,
                )
            ],
        }
    )
    metrics, official = public_health_persistence.load_health_rows(
        connection  # type: ignore[arg-type]
    )
    assert metrics[0]["period_end"] == "2026-09-30"
    assert metrics[0]["base_chica"] is True
    assert official[0]["period_end"] == "2026-10-31"
    assert official[0]["indicator_value"] == Decimal("12.50")
    assert official[0]["sources"] == [{"file_name": "ICAP_BM_202610.pdf"}]


def test_export_marks_equal_data_and_requires_force(tmp_path: Path, monkeypatch) -> None:
    current = _baseline(generated=date(2026, 12, 27))
    current_path = _write_json(tmp_path / "current.json", current)
    monkeypatch.setattr(
        public_health_persistence,
        "load_health_rows",
        lambda _connection: ([], []),
    )

    def fake_build(*_args: object, generated_on: date | None = None, **_kwargs: object):
        payload = copy.deepcopy(current)
        payload["generado"] = (
            generated_on if generated_on is not None else date(2026, 12, 28)
        ).isoformat()
        return payload

    monkeypatch.setattr(public_health_persistence, "build_payload", fake_build)
    output = tmp_path / "salud.json"
    result = public_health_persistence.export_public_health(
        object(),  # type: ignore[arg-type]
        output=output,
        current_path=current_path,
        today=date(2026, 12, 28),
    )
    assert result.changed is False
    assert json.loads(output.read_text(encoding="utf-8"))["generado"] == "2026-12-28"
    with pytest.raises(PublicHealthError, match=r"already exists|exists"):
        public_health_persistence.export_public_health(
            object(),  # type: ignore[arg-type]
            output=output,
            today=date(2026, 12, 28),
        )


def test_cli_export_public_health_writes_file(tmp_path: Path, monkeypatch) -> None:
    payload = _baseline()
    output = tmp_path / "salud.json"

    class FakeRepo:
        def __init__(self, _url: object) -> None:
            pass

        def connection(self):
            class Ctx:
                def __enter__(self) -> object:
                    return object()

                def __exit__(self, *_args: object) -> None:
                    return None

            return Ctx()

    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: cli.Settings(_env_file=None, database_url="postgresql://local/db"),
    )
    monkeypatch.setattr(cli, "PostgresRepository", FakeRepo)
    monkeypatch.setattr(
        cli,
        "export_public_health",
        lambda *_args, **_kwargs: public_health_persistence.ExportResult(
            payload=payload, changes=[], changed=True
        ),
    )
    result = runner.invoke(cli.app, ["export-public-health", "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert output.exists() or "public health written" in result.output


def _script_env() -> dict[str, str]:
    env = os.environ.copy()
    python_path = str(REPO_ROOT / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{python_path}{os.pathsep}{existing}" if existing else python_path
    env["PYTHON"] = Path(sys.executable).as_posix()
    env["NO_COLOR"] = "1"
    env.pop("GITHUB_TOKEN", None)
    env.pop("MBM_BIN", None)
    return env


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


def _run_publish_health(new_file: Path, remote: Path) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    return subprocess.run(
        [
            BASH,
            (REPO_ROOT / "scripts" / "publish_public_data.sh").as_posix(),
            "salud",
            new_file.as_posix(),
            remote.as_posix(),
        ],
        cwd=REPO_ROOT,
        env=_script_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


@pytest.mark.skipif(BASH is None, reason="bash is not installed")
def test_publish_script_salud_no_change_and_changes_file(tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    _git("init", "--bare", "--quiet", str(remote))
    current = _baseline(generated=date(2026, 12, 27))
    first = _write_json(tmp_path / "first.json", current)
    result = _run_publish_health(first, remote)
    assert result.returncode == 0, result.stdout + result.stderr
    files = set(
        _git("-C", str(remote), "ls-tree", "-r", "--name-only", "datos").stdout.splitlines()
    )
    assert files == {"README.md", "salud.json", "cambios-salud.json"}
    readme = subprocess.run(
        ["git", "-C", str(remote), "show", "datos:README.md"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "salud.json" in readme
    assert "cambios-salud.json" in readme
    assert (
        json.loads(
            subprocess.run(
                ["git", "-C", str(remote), "show", "datos:cambios-salud.json"],
                check=True,
                capture_output=True,
            ).stdout
        )
        == []
    )

    same_except_generated = copy.deepcopy(current)
    same_except_generated["generado"] = date(2026, 12, 28).isoformat()
    second = _write_json(tmp_path / "second.json", same_except_generated)
    result = _run_publish_health(second, remote)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no change" in result.stdout
    assert _git("-C", str(remote), "rev-list", "--count", "datos").stdout.strip() == "1"

    changed = copy.deepcopy(current)
    bank = next(item for item in changed["instituciones"] if item["id"] == "bbva_mexico")
    old_value = bank["capital"]["valor"]
    bank["capital"]["valor"] = "16.00"
    third = _write_json(tmp_path / "third.json", changed)
    result = _run_publish_health(third, remote)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _git("-C", str(remote), "rev-list", "--count", "datos").stdout.strip() == "2"
    commit_files = set(
        _git("-C", str(remote), "show", "--name-only", "--format=", "datos").stdout.splitlines()
    )
    assert commit_files == {"salud.json", "cambios-salud.json"}
    records = json.loads(
        subprocess.run(
            ["git", "-C", str(remote), "show", "datos:cambios-salud.json"],
            check=True,
            capture_output=True,
        ).stdout
    )
    assert len(records) == 1
    assert records[0]["id"] == "bbva_mexico"
    assert records[0]["campo"] == "capital"
    assert records[0]["antes"] == old_value
    assert records[0]["ahora"] == "16.00"


@pytest.mark.skipif(BASH is None, reason="bash is not installed")
def test_publish_script_salud_keeps_newest_500_changes(tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    _git("init", "--bare", "--quiet", str(remote))
    current = _baseline(generated=date(2026, 12, 27))
    first = _write_json(tmp_path / "first.json", current)
    result = _run_publish_health(first, remote)
    assert result.returncode == 0, result.stdout + result.stderr

    seed = tmp_path / "seed"
    _git("clone", "--quiet", "--branch", "datos", str(remote), str(seed))
    existing = [
        {
            "detectado": "2026-12-27",
            "id": f"old_{index}",
            "campo": "capital",
            "periodo": "2026-01-31",
            "antes": "1.00",
            "ahora": "2.00",
        }
        for index in range(500)
    ]
    (seed / "cambios-salud.json").write_text(
        json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    _git("-C", str(seed), "config", "user.name", "tester")
    _git("-C", str(seed), "config", "user.email", "tester@example.invalid")
    _git("-C", str(seed), "add", "cambios-salud.json")
    _git("-C", str(seed), "commit", "--quiet", "-m", "Seed changes")
    _git("-C", str(seed), "push", "--quiet", "origin", "HEAD:refs/heads/datos")

    changed = copy.deepcopy(current)
    bank = next(item for item in changed["instituciones"] if item["id"] == "bbva_mexico")
    bank["capital"]["valor"] = "16.00"
    changed["generado"] = "2026-12-28"
    changed_file = _write_json(tmp_path / "changed.json", changed)
    result = _run_publish_health(changed_file, remote)
    assert result.returncode == 0, result.stdout + result.stderr
    records = json.loads(
        subprocess.run(
            ["git", "-C", str(remote), "show", "datos:cambios-salud.json"],
            check=True,
            capture_output=True,
        ).stdout
    )
    assert len(records) == 500
    assert records[0]["id"] != "old_0"
    assert records[-1]["id"] == "bbva_mexico"


def test_read_bank_health_workflow_contract() -> None:
    text = (REPO_ROOT / ".github" / "workflows" / "read-bank-health.yml").read_text(
        encoding="utf-8"
    )
    workflow = yaml.safe_load(text)
    trigger = workflow.get("on", workflow.get(True))
    assert set(trigger) == {"workflow_dispatch", "schedule"}
    publish_input = trigger["workflow_dispatch"]["inputs"]["publish"]
    assert publish_input["type"] == "boolean"
    assert publish_input["default"] is False
    assert trigger["schedule"] == [{"cron": "47 14 * * 4"}]
    assert workflow["permissions"] == {}
    assert workflow["concurrency"] == {
        "group": "public-data",
        "cancel-in-progress": False,
    }
    jobs = workflow["jobs"]
    assert set(jobs) == {"build", "publish"}
    build = jobs["build"]
    publish = jobs["publish"]
    assert build["timeout-minutes"] == 90
    assert build["permissions"] == {"contents": "read"}
    assert publish["permissions"] == {"contents": "write"}
    assert "environment" not in build and "environment" not in publish
    for condition in (build["if"], publish["if"]):
        assert "github.ref == 'refs/heads/main'" in condition
        assert "github.event.repository.fork == false" in condition
    assert "github.event_name != 'schedule'" in build["if"]
    assert "vars.AUTO_HEALTH == 'on'" in build["if"]
    assert "needs.build.result == 'success'" in publish["if"]
    assert "inputs.publish" in publish["if"]
    assert "secrets." not in text
    assert "${{ github.token }}" in text
    assert "MBM_DATABASE_URL" in text
    assert "127.0.0.1:54322" in text
    assert re.search(r"https?://", text) is None
    for match in re.finditer(r"uses:\s*([^\s#]+)", text):
        assert re.search(r"@[0-9a-f]{40}$", match.group(1)), match.group(1)
    assert "pull_request" not in text and "pull_request_target" not in text
    assert "git push" not in text
    build_runs = "\n".join(step.get("run", "") for step in build["steps"])
    for command in (
        "mbm publish-definitions",
        "mbm download-health-files",
        "mbm closed-months --source cnbv_portfolio --count 25",
        "--store local --closed-months-only",
        "mbm backfill-report",
        "mbm calculate-metrics",
        "mbm publish-metrics",
        "mbm load-official-indicators --capital-files",
        "mbm load-official-indicators --sofipo-files",
        "mbm publish-official-indicators",
        "mbm export-public-health",
        "mbm check-public-data --kind salud",
    ):
        assert command in build_runs, command
    assert "read-cnbv-capital" not in build_runs
    assert "read-cnbv-sofipo" not in build_runs
    for step in build["steps"] + publish["steps"]:
        assert "${{" not in step.get("run", "")
    upload_steps = [
        step
        for step in build["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    ]
    assert len(upload_steps) == 1
    assert upload_steps[0]["with"]["path"] == "salud.json"
    assert "scripts/publish_public_data.sh salud artifact/salud.json" in "\n".join(
        step.get("run", "") for step in publish["steps"]
    )
    assert (REPO_ROOT / "docs" / "operations" / "bank-health.md").is_file()


def test_download_health_files_saves_the_spelling_with_spaces(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "BE BM 202612.xlsx" or name == "SH_Sofipos.xlsm":
            return _response(200, b"PK\x03\x04")
        return _response(404, b"missing")

    with _http_client(handler) as client:
        records = download_health_files(
            tmp_path,
            months=1,
            today=date(2026, 12, 28),
            client=client,
            sleeper=lambda _delay: None,
        )
    assert (tmp_path / "banks" / "BE_BM_202612.xlsx").is_file()
    assert {r.filename for r in records if r.status == "found"} == {
        "BE_BM_202612.xlsx",
        "SH_Sofipos.xlsm",
    }


def _bank_ids(payload: dict[str, Any]) -> list[str]:
    return [inst["id"] for inst in payload["instituciones"] if inst["tipo"] == "banco"]


def _set_capital(payload: dict[str, Any], inst_id: str, value: str | None, state: str) -> None:
    inst = next(item for item in payload["instituciones"] if item["id"] == inst_id)
    entry = payload["historia"][inst_id]["capital"][-1]
    for target in (inst["capital"], entry):
        target["valor"] = value
        target["estado"] = state


def test_merge_blocks_when_many_bank_capitals_jump() -> None:
    current = _baseline()
    new = copy.deepcopy(current)
    for inst_id in _bank_ids(new)[:4]:
        _set_capital(new, inst_id, "900.00", "single_file")
    with pytest.raises(public_health.PublicHealthError, match="changed too much at once"):
        public_health.merge_with_current(new, current)


def test_merge_does_not_hold_a_level_confirmed_the_month_before() -> None:
    current = _baseline()
    new = copy.deepcopy(current)
    inst_id = _bank_ids(new)[0]
    _set_capital(new, inst_id, "91.00", "single_file")
    new["historia"][inst_id]["capital"][-2].update(valor="90.00", estado="verified_two_files")
    merged, _ = public_health.merge_with_current(new, current)
    inst = next(item for item in merged["instituciones"] if item["id"] == inst_id)
    assert inst["capital"]["valor"] == "91.00"
    assert merged["avisos"] == []


def test_merge_keeps_published_capital_when_two_files_disagree() -> None:
    current = _baseline()
    new = copy.deepcopy(current)
    inst_id = _bank_ids(new)[0]
    before = next(item for item in current["instituciones"] if item["id"] == inst_id)
    _set_capital(new, inst_id, None, "not_verified")
    merged, changes = public_health.merge_with_current(new, current)
    inst = next(item for item in merged["instituciones"] if item["id"] == inst_id)
    assert inst["capital"] == before["capital"]
    assert merged["historia"][inst_id]["capital"] == current["historia"][inst_id]["capital"]
    assert changes == []
    assert len(merged["avisos"]) == 1 and "archivos distintos" in merged["avisos"][0]


def test_check_blocks_many_carried_institutions_and_carried_big_banks() -> None:
    current = _baseline()
    small = [item for item in _bank_ids(current) if item not in public_health.REQUIRED_BANKS]
    new = copy.deepcopy(current)
    new["arrastradas"] = small[:2]
    public_health.check_health_payload(new, current, today=_today())
    new["arrastradas"] = small[:3]
    with pytest.raises(public_health.PublicHealthError, match="missing in the new files"):
        public_health.check_health_payload(new, current, today=_today())
    new["arrastradas"] = ["bbva_mexico"]
    with pytest.raises(public_health.PublicHealthError, match="bbva_mexico is missing"):
        public_health.check_health_payload(new, current, today=_today())


def test_merge_holds_an_unconfirmed_level_for_every_following_month() -> None:
    current = _baseline()
    new = copy.deepcopy(current)
    inst_id = _bank_ids(new)[0]
    before = next(item for item in current["instituciones"] if item["id"] == inst_id)
    _set_capital(new, inst_id, "301.00", "single_file")
    new["historia"][inst_id]["capital"][-2].update(valor="300.00", estado="single_file")
    merged, changes = public_health.merge_with_current(new, current)
    inst = next(item for item in merged["instituciones"] if item["id"] == inst_id)
    assert inst["capital"] == before["capital"]
    assert merged["historia"][inst_id]["capital"] == current["historia"][inst_id]["capital"]
    assert changes == []
    assert len(merged["avisos"]) == 1

    _set_capital(new, inst_id, before["capital"]["valor"], "single_file")
    merged, _ = public_health.merge_with_current(new, current)
    inst = next(item for item in merged["instituciones"] if item["id"] == inst_id)
    assert inst["capital"]["valor"] == before["capital"]["valor"]


def test_check_rejects_a_file_generated_before_the_current_one() -> None:
    current = _baseline()
    new = copy.deepcopy(current)
    new["generado"] = "2026-01-01"
    with pytest.raises(public_health.PublicHealthError, match="before the current file"):
        public_health.check_health_payload(new, current, today=_today())


@pytest.mark.parametrize("newest_state", ["single_file", "not_verified"])
def test_merge_headline_follows_the_newest_publishable_month(newest_state: str) -> None:
    current = _baseline()
    new = copy.deepcopy(current)
    inst_id = _bank_ids(new)[0]
    # The published headline is the month before; that month is corrected in the new files.
    old_inst = next(item for item in current["instituciones"] if item["id"] == inst_id)
    previous = current["historia"][inst_id]["capital"][-2]
    current["historia"][inst_id]["capital"].pop()
    old_inst["capital"].update(periodo=previous["periodo"], valor=previous["valor"])
    new["historia"][inst_id]["capital"][-2].update(valor="11.00", estado="verified_two_files")
    _set_capital(new, inst_id, "90.00" if newest_state == "single_file" else None, newest_state)
    merged, _ = public_health.merge_with_current(new, current)
    inst = next(item for item in merged["instituciones"] if item["id"] == inst_id)
    assert (inst["capital"]["periodo"], inst["capital"]["valor"]) == (previous["periodo"], "11.00")
    assert inst["categoria"] is None
    public_health.validate_health_payload(merged)


def test_check_blocks_a_mass_disagreement_between_files() -> None:
    current = _baseline()
    new = copy.deepcopy(current)
    for inst_id in _bank_ids(new)[:11]:
        _set_capital(new, inst_id, None, "not_verified")
    merged, _ = public_health.merge_with_current(new, current)
    with pytest.raises(public_health.PublicHealthError, match="disagree on 11 banks"):
        public_health.check_health_payload(merged, current, today=_today())
    public_health.check_health_payload(merged, current, today=_today(), accept_revisions=True)
