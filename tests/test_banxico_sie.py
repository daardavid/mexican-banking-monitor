"""Tests for the Banxico SIE reader using only a small synthetic response.

The sample below follows the official SIE JSON format but contains invented values.
It is not real Banco de Mexico data and was never fetched from the network.
"""

from __future__ import annotations

import csv
import json
from dataclasses import FrozenInstanceError, replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from click import unstyle
from pydantic import SecretStr
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.ingestion import banxico_sie
from mx_bank_monitor.ingestion.banxico_sie import (
    AnnualInflation,
    SieFetchError,
    SieObservation,
    SieParseError,
    SieSeries,
    annual_inflation,
    fetch_sie,
    parse_sie_response,
    sie_url,
)
from mx_bank_monitor.settings import Settings

TOKEN = "SYNTHETIC_TOKEN_NEVER_LEAK_1234567890"
BODY_MARKER = "BODY_MARKER_MUST_NOT_APPEAR"
HEADER_MARKER = "HEADER_MARKER_MUST_NOT_APPEAR"
runner = CliRunner()
REAL_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "banxico" / "banxico_sie_real_sample.json"
)
REAL_SP1_TITLE = (
    "IPC Por objeto del gasto                                                         "
    "Nacional I n d i c e   G e n e r a l"
)


def _official_payload() -> dict[str, object]:
    """Synthetic official-format response; invented figures, not real SIE data."""
    return {
        "bmx": {
            "series": [
                {
                    "idSerie": "SP68257",
                    "titulo": "Valor de UDIS",
                    "datos": [
                        {"fecha": "01/01/2024", "dato": "8.123456"},
                        {"fecha": "02/01/2024", "dato": "N/E"},
                    ],
                },
                {
                    "idSerie": "SP1",
                    "titulo": "Precios al Consumidor (INPC)",
                    "datos": [
                        {"fecha": "01/01/2023", "dato": "100"},
                        {"fecha": "01/02/2023", "dato": "101.5"},
                        {"fecha": "01/01/2024", "dato": "108.25"},
                        {"fecha": "01/03/2024", "dato": "1,234.5"},
                        {"fecha": "01/04/2024", "dato": "N/E"},
                    ],
                },
                {
                    "idSerie": "SF43936",
                    "titulo": "CETES 28 d\u00edas",
                    "datos": [
                        {"fecha": "04/01/2024", "dato": "11.25"},
                        {"fecha": "11/01/2024", "dato": "N/E"},
                    ],
                },
            ]
        }
    }


def _payload_bytes(payload: dict[str, object] | None = None) -> bytes:
    body = _official_payload() if payload is None else payload
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _series(payload: dict[str, object], index: int) -> dict[str, object]:
    root = payload["bmx"]
    assert isinstance(root, dict)
    series = root["series"]
    assert isinstance(series, list)
    item = series[index]
    assert isinstance(item, dict)
    return item


def test_parse_official_format_synthetic_response() -> None:
    parsed = parse_sie_response(_payload_bytes())

    assert [item.code for item in parsed.series] == ["udi", "inpc", "cetes_28"]
    assert [item.series_id for item in parsed.series] == ["SP68257", "SP1", "SF43936"]

    udi = parsed.by_code("udi")
    assert udi.title == "Valor de UDIS"
    assert udi.observations == (
        SieObservation(date=date(2024, 1, 1), value=Decimal("8.123456")),
        SieObservation(date=date(2024, 1, 2), value=None),
    )
    assert udi.observations[1].value is None
    assert udi.observations[1].value is not Decimal(0)
    assert udi.observations[1].status == "not_available"
    assert udi.observations[0].status == "reported"

    inpc = parsed.by_code("inpc")
    assert inpc.observations[-2].value == Decimal("1234.5")
    assert inpc.observations[-1].value is None


def test_parse_accepts_missing_datos_as_empty_series() -> None:
    payload = _official_payload()
    del _series(payload, 0)["datos"]

    parsed = parse_sie_response(_payload_bytes(payload))

    assert parsed.by_code("udi").observations == ()


@pytest.mark.parametrize(
    "raw_fecha", ["32/01/2024", "01/13/2024", "1/01/2024", "31/02/2024", "2024-01-01"]
)
def test_parse_rejects_invalid_or_non_official_dates(raw_fecha: str) -> None:
    payload = _official_payload()
    udi = _series(payload, 0)
    datos = udi["datos"]
    assert isinstance(datos, list)
    first = datos[0]
    assert isinstance(first, dict)
    first["fecha"] = raw_fecha

    with pytest.raises(SieParseError):
        parse_sie_response(_payload_bytes(payload))


def test_parse_rejects_inpc_date_not_first_day_of_month() -> None:
    payload = _official_payload()
    inpc = _series(payload, 1)
    datos = inpc["datos"]
    assert isinstance(datos, list)
    first = datos[0]
    assert isinstance(first, dict)
    first["fecha"] = "02/01/2023"

    with pytest.raises(SieParseError, match="first day"):
        parse_sie_response(_payload_bytes(payload))


@pytest.mark.parametrize("dato", [8.123, "abc", "1,23.4", "", "NaN", "1e3"])
def test_parse_rejects_invalid_or_non_text_values(dato: object) -> None:
    payload = _official_payload()
    udi = _series(payload, 0)
    datos = udi["datos"]
    assert isinstance(datos, list)
    first = datos[0]
    assert isinstance(first, dict)
    first["dato"] = dato

    with pytest.raises(SieParseError):
        parse_sie_response(_payload_bytes(payload))


def test_parse_rejects_duplicate_date_with_different_value() -> None:
    payload = _official_payload()
    udi = _series(payload, 0)
    datos = udi["datos"]
    assert isinstance(datos, list)
    datos.append({"fecha": "01/01/2024", "dato": "8.999999"})

    with pytest.raises(SieParseError, match="different value"):
        parse_sie_response(_payload_bytes(payload))


def test_parse_deduplicates_duplicate_date_with_same_value() -> None:
    payload = _official_payload()
    udi = _series(payload, 0)
    datos = udi["datos"]
    assert isinstance(datos, list)
    datos.append({"fecha": "01/01/2024", "dato": "8.123456"})

    parsed = parse_sie_response(_payload_bytes(payload))

    assert parsed.by_code("udi").observations[0] == SieObservation(
        date=date(2024, 1, 1), value=Decimal("8.123456")
    )
    assert len(parsed.by_code("udi").observations) == 2


def test_parse_rejects_missing_series() -> None:
    payload = _official_payload()
    root = payload["bmx"]
    assert isinstance(root, dict)
    series = root["series"]
    assert isinstance(series, list)
    series.pop(2)

    with pytest.raises(SieParseError, match="missing series SF43936"):
        parse_sie_response(_payload_bytes(payload))


def test_parse_rejects_unknown_and_duplicate_series() -> None:
    payload = _official_payload()
    root = payload["bmx"]
    assert isinstance(root, dict)
    series = root["series"]
    assert isinstance(series, list)
    series.append({"idSerie": "SP99999", "titulo": "Unknown", "datos": []})

    with pytest.raises(SieParseError, match="unknown series"):
        parse_sie_response(_payload_bytes(payload))

    payload = _official_payload()
    root = payload["bmx"]
    assert isinstance(root, dict)
    series = root["series"]
    assert isinstance(series, list)
    series.append(dict(series[0]))

    with pytest.raises(SieParseError, match="duplicate series"):
        parse_sie_response(_payload_bytes(payload))


def test_parse_rejects_non_json_or_malformed_structure() -> None:
    for content in (b"", b"not json", b"[]", b'{"bmx": {}}', b'{"bmx": {"series": []}}'):
        with pytest.raises(SieParseError):
            parse_sie_response(content)


@pytest.mark.parametrize(
    ("index", "title"),
    [
        (0, "Otro indicador"),
        (1, "Indice general de precios"),
        (2, "CETES 91 dias"),
        (2, "Certificados de la Tesoreria 182"),
    ],
)
def test_parse_rejects_title_mismatch_and_keeps_nothing(index: int, title: str) -> None:
    payload = _official_payload()
    _series(payload, index)["titulo"] = title

    with pytest.raises(SieParseError, match="title does not match"):
        parse_sie_response(_payload_bytes(payload))


def test_title_matching_ignores_accents_case_and_reviewed_alternatives() -> None:
    payload = _official_payload()
    _series(payload, 0)["titulo"] = "UNIDADES DE INVERSION"
    _series(payload, 1)["titulo"] = "INPC"
    _series(payload, 2)["titulo"] = "Certificados de la Tesorer\u00eda (28 d\u00edas)"

    parsed = parse_sie_response(_payload_bytes(payload))

    assert [item.series_id for item in parsed.series] == ["SP68257", "SP1", "SF43936"]


def test_real_sp1_title_is_accepted_and_similar_siblings_are_refused() -> None:
    payload = _official_payload()
    inpc = _series(payload, 1)
    inpc["titulo"] = REAL_SP1_TITLE
    parsed = parse_sie_response(_payload_bytes(payload))
    assert parsed.by_code("inpc").title == REAL_SP1_TITLE

    for sibling in (
        REAL_SP1_TITLE.replace("Nacional I n d i c e", "Nacional Subyacente I n d i c e"),
        REAL_SP1_TITLE.replace("Nacional I n d i c e", "Nacional Alimentos I n d i c e"),
        f"{REAL_SP1_TITLE} Variacion",
    ):
        sibling_payload = _official_payload()
        _series(sibling_payload, 1)["titulo"] = sibling
        with pytest.raises(SieParseError, match="title does not match"):
            parse_sie_response(_payload_bytes(sibling_payload))


def test_real_response_fixture_titles_values_and_annual_inflation() -> None:
    parsed = parse_sie_response(REAL_FIXTURE.read_bytes())

    assert [series.title for series in parsed.series] == [
        "Valor de UDIS",
        REAL_SP1_TITLE,
        "Valores gubernamentales                        Resultados de la subasta "
        "semanal Tasa de rendimiento                            Cetes a 28 d\u00edas",
    ]
    values = {
        (series.code, observation.date): observation.value
        for series in parsed.series
        for observation in series.observations
    }
    assert values[("udi", date(2026, 12, 26))] == Decimal("8.994510")
    assert values[("udi", date(2022, 1, 1))] == Decimal("7.108676")
    assert values[("cetes_28", date(2026, 12, 24))] == Decimal("6.35")
    assert values[("cetes_28", date(2022, 1, 6))] == Decimal("5.51")
    assert values[("inpc", date(2022, 1, 1))] == Decimal("118.002")
    assert values[("inpc", date(2026, 11, 1))] == Decimal("148.176")

    inflation = {
        item.date: item.value.scaleb(2)
        for item in annual_inflation(parsed.by_code("inpc"))
    }
    assert inflation == {
        date(2022, 1, 1): Decimal("7.0701388258778695"),
        date(2026, 11, 1): Decimal("3.8774580251673735"),
    }


def test_annual_inflation_is_exact_and_only_when_both_months_exist() -> None:
    parsed = parse_sie_response(_payload_bytes())

    inflation = annual_inflation(parsed.by_code("inpc"))

    assert inflation == (
        AnnualInflation(date=date(2024, 1, 1), value=Decimal("0.082500000000000000")),
    )
    assert isinstance(inflation[0].value, Decimal)
    # 2024-03 has no 2023-03 base month; gaps and missing months produce no row.
    assert [item.date for item in inflation] == [date(2024, 1, 1)]


def test_annual_inflation_skips_gap_in_base_or_current_month() -> None:
    inpc = SieSeries(
        code="inpc",
        series_id="SP1",
        title="INPC",
        observations=(
            SieObservation(date=date(2023, 5, 1), value=None),
            SieObservation(date=date(2023, 6, 1), value=Decimal("100")),
            SieObservation(date=date(2024, 5, 1), value=Decimal("110")),
            SieObservation(date=date(2024, 6, 1), value=None),
        ),
    )

    assert annual_inflation(inpc) == ()


def test_annual_inflation_rounds_half_even_once_to_18_places() -> None:
    # Halfway values at the 18th decimal place choose the even final digit.
    inpc = SieSeries(
        code="inpc",
        series_id="SP1",
        title="INPC",
        observations=(
            SieObservation(date=date(2018, 1, 1), value=Decimal("2000000000000000000")),
            SieObservation(date=date(2019, 1, 1), value=Decimal("3000000000000000001")),
            SieObservation(date=date(2021, 1, 1), value=Decimal("2000000000000000000")),
            SieObservation(date=date(2022, 1, 1), value=Decimal("3000000000000000003")),
        ),
    )

    assert annual_inflation(inpc) == (
        AnnualInflation(date=date(2019, 1, 1), value=Decimal("0.500000000000000000")),
        AnnualInflation(date=date(2022, 1, 1), value=Decimal("0.500000000000000002")),
    )


def test_annual_inflation_rejects_wrong_series_and_zero_base() -> None:
    wrong = SieSeries(code="udi", series_id="SP68257", title="UDI", observations=())
    with pytest.raises(ValueError):
        annual_inflation(wrong)

    zero_base = SieSeries(
        code="inpc",
        series_id="SP1",
        title="INPC",
        observations=(
            SieObservation(date=date(2023, 1, 1), value=Decimal("0")),
            SieObservation(date=date(2024, 1, 1), value=Decimal("100")),
        ),
    )
    with pytest.raises(ValueError):
        annual_inflation(zero_base)


def test_sie_url_uses_official_https_origin_and_ids() -> None:
    url = sie_url(date(2023, 1, 1), date(2024, 12, 31))

    assert url == (
        "https://www.banxico.org.mx/SieAPIRest/service/v1/series/"
        "SP68257,SP1,SF43936/datos/2023-01-01/2024-12-31"
    )
    with pytest.raises(ValueError):
        sie_url(date(2024, 1, 2), date(2024, 1, 1))


def test_fetch_sie_sends_token_only_in_header_to_official_host(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(banxico_sie, "_sleep", sleeps.append)
    seen: list[httpx.Request] = []
    content = _payload_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=content)

    with httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        result = fetch_sie(client, SecretStr(TOKEN), date(2023, 1, 1), date(2024, 12, 31))

    assert result == content
    assert sleeps == []
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "GET"
    assert request.url.scheme == "https"
    assert request.url.host == "www.banxico.org.mx"
    assert request.url.port is None
    assert request.url.path == (
        "/SieAPIRest/service/v1/series/SP68257,SP1,SF43936/datos/2023-01-01/2024-12-31"
    )
    assert request.headers["Bmx-Token"] == TOKEN
    assert TOKEN not in str(request.url)
    assert request.url.query == b""
    assert "timeout" in request.extensions


def test_fetch_sie_refuses_redirects(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(banxico_sie, "_sleep", sleeps.append)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            302,
            headers={"Location": "https://evil.example/steal", "X-Secret": HEADER_MARKER},
            content=f"{TOKEN} {BODY_MARKER}".encode(),
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client,
        pytest.raises(SieFetchError, match="redirect was refused") as caught,
    ):
        fetch_sie(client, SecretStr(TOKEN), date(2024, 1, 1), date(2024, 1, 31))

    assert len(seen) == 1
    assert sleeps == []
    message = str(caught.value)
    assert "302" in message
    for forbidden in (TOKEN, HEADER_MARKER, BODY_MARKER):
        assert forbidden not in message


def test_fetch_sie_retries_429_and_5xx_up_to_three_tries(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(banxico_sie, "_sleep", sleeps.append)
    calls: list[str] = []
    statuses = [429, 503, 200]
    content = _payload_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["Bmx-Token"])
        status = statuses[len(calls) - 1]
        return httpx.Response(status, content=content if status == 200 else b"noise")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = fetch_sie(client, SecretStr(TOKEN), date(2024, 1, 1), date(2024, 1, 31))

    assert result == content
    assert calls == [TOKEN, TOKEN, TOKEN]
    assert sleeps == [1.0, 2.0]


def test_fetch_sie_retries_transport_errors_and_then_fails_safely(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(banxico_sie, "_sleep", sleeps.append)
    content = _payload_bytes()
    calls: list[int] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ConnectError(f"{TOKEN} {HEADER_MARKER} {BODY_MARKER}")
        return httpx.Response(200, content=content)

    with httpx.Client(transport=httpx.MockTransport(flaky)) as client:
        assert fetch_sie(client, SecretStr(TOKEN), date(2024, 1, 1), date(2024, 1, 31)) == content
    assert len(calls) == 3
    assert sleeps == [1.0, 2.0]

    failing_calls: list[int] = []

    def failing(request: httpx.Request) -> httpx.Response:
        failing_calls.append(1)
        raise httpx.ReadTimeout(f"{TOKEN} {HEADER_MARKER} {BODY_MARKER}")

    with (
        httpx.Client(transport=httpx.MockTransport(failing)) as client,
        pytest.raises(SieFetchError, match="transport") as caught,
    ):
        fetch_sie(client, SecretStr(TOKEN), date(2024, 1, 1), date(2024, 1, 31))
    assert len(failing_calls) == 3
    message = str(caught.value)
    for forbidden in (TOKEN, HEADER_MARKER, BODY_MARKER):
        assert forbidden not in message


@pytest.mark.parametrize(
    ("status", "expected_attempts", "fragment"),
    [
        (429, 3, "HTTP 429"),
        (500, 3, "HTTP 500"),
        (502, 3, "HTTP 502"),
        (400, 1, "HTTP 400"),
        (404, 1, "HTTP 404"),
        (403, 1, "HTTP 403"),
    ],
)
def test_fetch_sie_status_handling_and_safe_errors(
    monkeypatch,
    status: int,
    expected_attempts: int,
    fragment: str,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(banxico_sie, "_sleep", sleeps.append)
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(
            status,
            headers={"X-Secret": HEADER_MARKER},
            content=f"{TOKEN} {BODY_MARKER}".encode(),
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(SieFetchError, match=fragment) as caught,
    ):
        fetch_sie(client, SecretStr(TOKEN), date(2024, 1, 1), date(2024, 1, 31))

    assert len(attempts) == expected_attempts
    assert caught.value.status_code == status
    message = str(caught.value)
    for forbidden in (TOKEN, HEADER_MARKER, BODY_MARKER):
        assert forbidden not in message
    if expected_attempts == 3:
        assert sleeps == [1.0, 2.0]


def test_fetch_sie_rejects_empty_token_without_network(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("network must not be called")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(SieFetchError, match="token is empty"),
    ):
        fetch_sie(client, SecretStr(""), date(2024, 1, 1), date(2024, 1, 31))


def _write_saved_response(tmp_path: Path) -> tuple[Path, bytes]:
    content = _payload_bytes()
    path = tmp_path / "response.json"
    path.write_bytes(content)
    return path, content


def test_cli_reads_saved_response_without_token(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))
    response_path, content = _write_saved_response(tmp_path)
    output = tmp_path / "out" / "banxico.csv"

    result = runner.invoke(
        cli.app,
        [
            "read-banxico",
            "--from",
            "2023-01",
            "--to",
            "2024-12",
            "--output",
            str(output),
            "--response",
            str(response_path),
        ],
    )

    assert result.exit_code == 0, result.output
    rows = list(csv.DictReader(output.read_text(encoding="utf-8").splitlines()))
    assert list(rows[0]) == [
        "series_code",
        "series_id",
        "title",
        "date",
        "value",
        "status",
        "source_url",
        "response_sha256",
    ]
    assert rows[0]["series_code"] == "udi"
    assert rows[0]["series_id"] == "SP68257"
    assert rows[0]["date"] == "2024-01-01"
    assert rows[0]["value"] == "8.123456"
    assert rows[0]["status"] == "reported"
    gap = next(row for row in rows if row["date"] == "2024-01-02")
    assert gap["value"] == ""
    assert gap["status"] == "not_available"
    annual = next(row for row in rows if row["series_code"] == "inpc_annual")
    assert annual["series_id"] == "SP1"
    assert annual["date"] == "2024-01-01"
    assert annual["value"] == "0.082500000000000000"
    assert annual["status"] == "calculated"
    digest = sha256(content).hexdigest()
    assert len(rows) == 10
    assert all(row["source_url"] == "" for row in rows)
    assert all(row["response_sha256"] == digest for row in rows)
    assert TOKEN not in output.read_text(encoding="utf-8")


def test_cli_does_not_overwrite_without_force_and_force_works(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))
    response_path, _ = _write_saved_response(tmp_path)
    output = tmp_path / "existing.csv"
    output.write_text("keep me\n", encoding="utf-8")

    result = runner.invoke(
        cli.app,
        [
            "read-banxico",
            "--from",
            "2023-01",
            "--to",
            "2024-12",
            "--output",
            str(output),
            "--response",
            str(response_path),
        ],
    )

    assert result.exit_code == 1
    assert "already exists" in result.output
    assert output.read_text(encoding="utf-8") == "keep me\n"

    result = runner.invoke(
        cli.app,
        [
            "read-banxico",
            "--from",
            "2023-01",
            "--to",
            "2024-12",
            "--output",
            str(output),
            "--response",
            str(response_path),
            "--force",
        ],
    )

    assert result.exit_code == 0, result.output
    assert output.read_text(encoding="utf-8").startswith("series_code,series_id,title,")


def test_cli_without_response_and_token_fails_with_variable_name(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))

    def no_client(*_: object, **__: object) -> None:
        raise AssertionError("network must not be called without a token")

    monkeypatch.setattr(cli.httpx, "Client", no_client)
    output = tmp_path / "banxico.csv"

    result = runner.invoke(
        cli.app,
        [
            "read-banxico",
            "--from",
            "2024-01",
            "--to",
            "2024-12",
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 1
    assert "MBM_BANXICO_TOKEN or BANXICO_API_KEY is not configured" in result.output
    assert not output.exists()


class _DummyClient:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs

    def __enter__(self) -> _DummyClient:
        return self

    def __exit__(self, *_: object) -> None:
        return None


@pytest.mark.parametrize("env_name", ["MBM_BANXICO_TOKEN", "BANXICO_API_KEY"])
def test_cli_error_never_shows_token_value_from_either_name(
    tmp_path, monkeypatch, env_name: str
) -> None:
    monkeypatch.delenv("MBM_BANXICO_TOKEN", raising=False)
    monkeypatch.delenv("BANXICO_API_KEY", raising=False)
    malformed = TOKEN + "\n"
    monkeypatch.setenv(env_name, malformed)
    settings = Settings(_env_file=None)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli.httpx, "Client", _DummyClient)
    output = tmp_path / "out.csv"

    result = runner.invoke(
        cli.app,
        [
            "read-banxico",
            "--from",
            "2024-01",
            "--to",
            "2024-12",
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 1
    assert "invalid format" in result.output
    assert TOKEN not in result.output
    assert TOKEN not in repr(settings)
    assert not output.exists()


def test_cli_save_response_writes_exact_api_bytes(tmp_path, monkeypatch) -> None:
    content = _payload_bytes()
    settings = Settings(_env_file=None, mbm_banxico_token=SecretStr(TOKEN))
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli.httpx, "Client", _DummyClient)
    monkeypatch.setattr(
        cli,
        "fetch_sie",
        lambda *_args, **_kwargs: content,
    )
    output = tmp_path / "out.csv"
    saved = tmp_path / "nested" / "response.json"

    result = runner.invoke(
        cli.app,
        [
            "read-banxico",
            "--from",
            "2023-01",
            "--to",
            "2024-12",
            "--output",
            str(output),
            "--save-response",
            str(saved),
        ],
    )

    assert result.exit_code == 0, result.output
    assert saved.read_bytes() == content
    parse_sie_response(saved.read_bytes())
    assert output.read_text(encoding="utf-8").startswith("series_code,series_id,title,")


def test_cli_save_response_refuses_overwrite_without_force_and_force_works(
    tmp_path, monkeypatch
) -> None:
    content = _payload_bytes()
    settings = Settings(_env_file=None, mbm_banxico_token=SecretStr(TOKEN))
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli.httpx, "Client", _DummyClient)
    monkeypatch.setattr(
        cli,
        "fetch_sie",
        lambda *_args, **_kwargs: content,
    )
    output = tmp_path / "out.csv"
    saved = tmp_path / "saved.json"
    saved.write_bytes(b"keep me")
    base = [
        "read-banxico",
        "--from",
        "2023-01",
        "--to",
        "2024-12",
        "--output",
        str(output),
        "--save-response",
        str(saved),
    ]

    refused = runner.invoke(cli.app, base)

    assert refused.exit_code == 1
    assert "already exists" in refused.output
    assert saved.read_bytes() == b"keep me"
    assert not output.exists()

    forced = runner.invoke(cli.app, [*base, "--force"])

    assert forced.exit_code == 0, forced.output
    assert saved.read_bytes() == content


def test_cli_save_response_refuses_same_path_as_output(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))
    same = tmp_path / "same.csv"

    result = runner.invoke(
        cli.app,
        [
            "read-banxico",
            "--from",
            "2023-01",
            "--to",
            "2024-12",
            "--output",
            str(same),
            "--save-response",
            str(same),
        ],
    )

    assert result.exit_code != 0
    plain = " ".join(unstyle(result.output).replace("│", " ").split())
    assert "must not be the same as --output" in plain
    assert not same.exists()


def test_cli_save_response_never_writes_when_content_contains_the_key(
    tmp_path, monkeypatch
) -> None:
    payload = _official_payload()
    payload["leak"] = TOKEN
    content = _payload_bytes(payload)
    settings = Settings(_env_file=None, mbm_banxico_token=SecretStr(TOKEN))
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli.httpx, "Client", _DummyClient)
    monkeypatch.setattr(
        cli,
        "fetch_sie",
        lambda *_args, **_kwargs: content,
    )
    output = tmp_path / "out.csv"
    saved = tmp_path / "saved.json"

    result = runner.invoke(
        cli.app,
        [
            "read-banxico",
            "--from",
            "2023-01",
            "--to",
            "2024-12",
            "--output",
            str(output),
            "--save-response",
            str(saved),
        ],
    )

    assert result.exit_code == 1
    assert "contains the API token" in result.output
    assert TOKEN not in result.output
    assert not saved.exists()
    assert not output.exists()


def test_cli_fetches_live_when_token_is_configured_without_leaking_it(
    tmp_path, monkeypatch
) -> None:
    content = _payload_bytes()
    settings = Settings(_env_file=None, mbm_banxico_token=SecretStr(TOKEN))
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    seen: list[dict[str, object]] = []

    class DummyClient:
        def __init__(self, **kwargs: object) -> None:
            seen.append({"client": kwargs})

        def __enter__(self) -> DummyClient:
            return self

        def __exit__(self, *_: object) -> None:
            return None

    def fake_fetch(
        client: object,
        token: SecretStr,
        start: date,
        end: date,
    ) -> bytes:
        seen.append({"client_instance": client, "token": token, "start": start, "end": end})
        return content

    monkeypatch.setattr(cli.httpx, "Client", DummyClient)
    monkeypatch.setattr(cli, "fetch_sie", fake_fetch)
    output = tmp_path / "live.csv"

    result = runner.invoke(
        cli.app,
        [
            "read-banxico",
            "--from",
            "2023-01",
            "--to",
            "2024-12",
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 0, result.output
    assert not isinstance(seen[1]["token"], str)
    assert isinstance(seen[1]["token"], SecretStr)
    assert seen[1]["token"].get_secret_value() == TOKEN
    assert seen[1]["start"] == date(2023, 1, 1)
    assert seen[1]["end"] == date(2024, 12, 31)
    assert seen[0]["client"] == {"timeout": 30.0, "follow_redirects": False}
    text = output.read_text(encoding="utf-8")
    assert "inpc_annual" in text
    assert TOKEN not in text
    assert TOKEN not in result.output


def test_cli_saved_response_does_not_use_or_leak_configured_token(tmp_path, monkeypatch) -> None:
    settings = Settings(_env_file=None, mbm_banxico_token=SecretStr(TOKEN))
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    response_path, _ = _write_saved_response(tmp_path)
    output = tmp_path / "saved.csv"

    def no_fetch(*_: object, **__: object) -> bytes:
        raise AssertionError("saved response must not call fetch_sie")

    monkeypatch.setattr(cli, "fetch_sie", no_fetch)
    result = runner.invoke(
        cli.app,
        [
            "read-banxico",
            "--from",
            "2023-01",
            "--to",
            "2024-12",
            "--output",
            str(output),
            "--response",
            str(response_path),
        ],
    )

    assert result.exit_code == 0, result.output
    text = output.read_text(encoding="utf-8")
    assert TOKEN not in text
    assert TOKEN not in result.output


def test_cli_rejects_inverted_month_range(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))
    response_path, _ = _write_saved_response(tmp_path)

    result = runner.invoke(
        cli.app,
        [
            "read-banxico",
            "--from",
            "2024-02",
            "--to",
            "2024-01",
            "--output",
            str(tmp_path / "out.csv"),
            "--response",
            str(response_path),
        ],
    )

    assert result.exit_code != 0
    assert "--from must not follow --to" in unstyle(result.output)


def test_module_does_not_use_float_arithmetic() -> None:
    source = Path(banxico_sie.__file__).read_text(encoding="utf-8")
    assert "float(" not in source
    assert "import math" not in source
    assert "from math" not in source
    assert "Decimal(" in source
    assert "Fraction(" in source


def test_observation_object_is_frozen() -> None:
    observation = SieObservation(date=date(2024, 1, 1), value=Decimal("1"))
    with pytest.raises(FrozenInstanceError):
        observation.value = Decimal("2")  # type: ignore[misc]


def test_replace_keeps_frozen_series_usable() -> None:
    parsed = parse_sie_response(_payload_bytes())
    udi = parsed.by_code("udi")
    changed = replace(udi, title="UDI changed")
    assert changed.title == "UDI changed"
    assert parsed.by_code("udi").title == "Valor de UDIS"


def test_cli_rejects_dates_outside_the_requested_months(tmp_path) -> None:
    response = tmp_path / "response.json"
    response.write_bytes(_payload_bytes())
    output = tmp_path / "out.csv"

    result = runner.invoke(
        cli.app,
        [
            "read-banxico",
            "--from",
            "2010-01",
            "--to",
            "2010-01",
            "--output",
            str(output),
            "--response",
            str(response),
        ],
    )

    assert result.exit_code == 1
    assert "outside the requested months" in result.output
    assert not output.exists()


@pytest.mark.parametrize(
    ("index", "title"),
    [
        (1, "INPC subyacente"),
        (1, "\u00cdndice Nacional de Precios al Consumidor, Variaci\u00f3n anual"),
        (2, "Cetes a 28 d\u00edas, Monto asignado"),
        (2, "Cetes a 28 d\u00edas, Plazo en d\u00edas"),
        (2, "Cetes a 28 d\u00edas, promedio mensual"),
        (0, "=UDIS"),
        (0, "UDIS\n"),
    ],
)
def test_parse_rejects_sibling_series_and_unsafe_titles(index: int, title: str) -> None:
    payload = _official_payload()
    _series(payload, index)["titulo"] = title

    with pytest.raises(SieParseError, match="title"):
        parse_sie_response(_payload_bytes(payload))


def test_parse_rejects_a_series_error_and_deep_nesting() -> None:
    payload = _official_payload()
    _series(payload, 0)["error"] = BODY_MARKER
    with pytest.raises(SieParseError, match="returned with an error") as caught:
        parse_sie_response(_payload_bytes(payload))
    assert BODY_MARKER not in str(caught.value)
    with pytest.raises(SieParseError):
        parse_sie_response(b"[" * 200_000)


@pytest.mark.parametrize("token", [TOKEN + "\n", TOKEN + "\u00f1", TOKEN + " x"])
def test_a_malformed_token_is_never_sent_or_shown(token: str) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request may be sent")

    with (
        httpx.Client(transport=httpx.MockTransport(refuse)) as client,
        pytest.raises(SieFetchError, match="invalid format") as caught,
    ):
        fetch_sie(client, SecretStr(token), date(2024, 1, 1), date(2024, 1, 31))
    assert caught.value.__context__ is None
    assert TOKEN not in str(caught.value)


def test_cli_rejects_a_series_without_data_and_keeps_the_saved_response(tmp_path) -> None:
    payload = _official_payload()
    del _series(payload, 0)["datos"]
    response = tmp_path / "response.json"
    response.write_bytes(_payload_bytes(payload))
    output = tmp_path / "out.csv"
    base = ["read-banxico", "--from", "2023-01", "--to", "2024-12", "--response", str(response)]

    empty = runner.invoke(cli.app, [*base, "--output", str(output)])
    same = runner.invoke(cli.app, [*base, "--output", str(response), "--force"])

    assert empty.exit_code == 1
    assert "SP68257 has no data" in empty.output
    assert not output.exists()
    assert same.exit_code != 0
    assert response.read_bytes() == _payload_bytes(payload)
