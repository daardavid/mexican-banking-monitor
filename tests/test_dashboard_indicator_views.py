"""Streamlit AppTest tests for the official indicator dashboard views."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from mx_bank_monitor.settings import get_settings

APP_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "mx_bank_monitor"
    / "dashboard"
    / "app.py"
)
BASE_URL = "https://project.supabase.test"
PUBLISHABLE_KEY = "sb_publishable_indicator_views_test_key"
SECRET_KEY_SENTINEL = "sb_secret_MUST_NEVER_APPEAR_ON_PAGE_INDICATORS"
BACKEND_BODY_SENTINEL = "PRIVATE_BACKEND_INDICATOR_ERROR_BODY_999"
SAMPLE_SHA = "b" * 64

VIEW_BANK_CAPITAL = "Capital de los bancos"
VIEW_SOFIPOS = "SOFIPOs"
VIEW_CETES = "CETES, inflación y UDI"


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    for name in (
        "MBM_SUPABASE_URL",
        "MBM_SUPABASE_PUBLISHABLE_KEY",
        "MBM_SUPABASE_SECRET_KEY",
        "MBM_DATABASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    st.cache_data.clear()
    try:
        yield
    finally:
        get_settings.cache_clear()
        st.cache_data.clear()


def _configure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)
    monkeypatch.setenv("MBM_SUPABASE_SECRET_KEY", SECRET_KEY_SENTINEL)


def _install_mock_http(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []
    real_client = httpx.Client

    def wrapped_handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    transport = httpx.MockTransport(wrapped_handler)

    def make_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", make_client)
    return requests


def _indicator_row(
    *,
    indicator_code: str,
    subject_code: str,
    subject_label: str,
    period_end: str,
    indicator_value: str | None,
    unit_code: str = "percent",
    verification_status: str = "verified_two_files",
    category: str | None = "I",
    status_reason: str | None = None,
    file_name: str = "ICAP_BM_202606.pdf",
    locator: str = "page 1, line 1",
) -> dict[str, Any]:
    return {
        "indicator_code": indicator_code,
        "subject_code": subject_code,
        "subject_label": subject_label,
        "period_end": period_end,
        "indicator_value": indicator_value,
        "unit_code": unit_code,
        "verification_status": verification_status,
        "status_reason": status_reason,
        "category": category,
        "sources": [
            {
                "file_name": file_name,
                "sha256": SAMPLE_SHA,
                "locator": locator,
            }
        ],
        "loaded_at": "2026-06-30T18:30:00+00:00",
    }


def _empty_response(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        content=b"[]",
        headers={"Content-Range": "*/0"},
        request=request,
    )


def _indicator_json_response(
    request: httpx.Request,
    rows: list[dict[str, Any]],
) -> httpx.Response:
    if not rows:
        return httpx.Response(
            200,
            content=b"[]",
            headers={"Content-Range": "*/0"},
            request=request,
        )
    rendered: list[str] = []
    for row in rows:
        placeholder = "__INDICATOR_VALUE__"
        value = row["indicator_value"]
        if value is None:
            rendered.append(json.dumps(row))
        else:
            encoded = json.dumps({**row, "indicator_value": placeholder})
            rendered.append(encoded.replace(f'"{placeholder}"', str(value)))
    return httpx.Response(
        200,
        content=("[" + ",".join(rendered) + "]").encode("utf-8"),
        headers={
            "Content-Range": f"0-{len(rows) - 1}/{len(rows)}",
            "Content-Type": "application/json",
        },
        request=request,
    )


def _metric_row() -> dict[str, Any]:
    return {
        "metric_code": "loans_to_deposits",
        "institution_code": "bank_alfa",
        "period_end": "2026-06-30",
        "metric_observation_id": 1,
        "metric_definition_version": 1,
        "metric_label": "Loans to deposits",
        "methodology_description": "Divide gross loans by traditional deposits.",
        "institution_label": "Banco Alfa",
        "reporting_scope_code": "individual_legal_entity",
        "reporting_scope_label": "Individual legal entity",
        "metric_value": "0.950000000000000000",
        "output_unit_code": "ratio",
        "display_format": "percent",
        "display_decimal_places": 2,
        "comparability": "EXACT",
        "inputs": [
            {
                "role": "denominator",
                "concept_code": "traditional_deposits",
                "value": "1000000",
                "unit_code": "MXN",
                "comparability": "EXACT",
                "mapping_version": 1,
                "reported_fact_id": 1,
                "accepted_by": "SYSTEM_POLICY",
                "accepted_at": "2026-06-30T15:00:00+00:00",
                "registration_code": "040001",
                "source_concept_code": "40100001",
                "source_code": "cnbv_portfolio",
                "source_url": "https://example.test/data.zip",
                "source_sha256": SAMPLE_SHA,
                "source_first_observed_at": "2026-06-30T14:00:00+00:00",
                "source_locator": {"member": "sh_datos_40.csv", "line": 10},
            },
            {
                "role": "numerator",
                "concept_code": "gross_loans",
                "value": "950000",
                "unit_code": "MXN",
                "comparability": "EXACT",
                "mapping_version": 1,
                "reported_fact_id": 2,
                "accepted_by": "SYSTEM_POLICY",
                "accepted_at": "2026-06-30T15:00:00+00:00",
                "registration_code": "040001",
                "source_concept_code": "40100002",
                "source_code": "cnbv_portfolio",
                "source_url": "https://example.test/data.zip",
                "source_sha256": SAMPLE_SHA,
                "source_first_observed_at": "2026-06-30T14:00:00+00:00",
                "source_locator": {"member": "sh_datos_40.csv", "line": 11},
            },
        ],
        "calculated_at": "2026-06-30T18:00:00+00:00",
        "published_at": "2026-06-30T18:30:00+00:00",
    }


def _metrics_json_response(
    request: httpx.Request,
    rows: list[dict[str, Any]],
) -> httpx.Response:
    if not rows:
        return _empty_response(request)
    rendered: list[str] = []
    for row in rows:
        placeholder = "__METRIC_VALUE__"
        value = str(row["metric_value"])
        encoded = json.dumps({**row, "metric_value": placeholder})
        rendered.append(encoded.replace(f'"{placeholder}"', value))
    return httpx.Response(
        200,
        content=("[" + ",".join(rendered) + "]").encode("utf-8"),
        headers={"Content-Range": f"0-{len(rows) - 1}/{len(rows)}"},
        request=request,
    )


def _run_indicator_view(
    monkeypatch: pytest.MonkeyPatch,
    view: str,
    rows: list[dict[str, Any]],
) -> tuple[AppTest, list[httpx.Request]]:
    _configure(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/official_indicators_v1"):
            return _indicator_json_response(request, rows)
        if request.url.path.endswith("/regulatory_bank_metrics_v1"):
            return _empty_response(request)
        raise AssertionError(f"unexpected path: {request.url.path}")

    requests = _install_mock_http(monkeypatch, handler)
    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    assert not at.exception
    at.radio[0].set_value(view).run()
    assert not at.exception
    return at, requests


def _plotly_specs(at: AppTest) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    for element in at.get("plotly_chart"):
        proto = element.proto
        raw_spec = getattr(proto, "spec", None)
        if not raw_spec and hasattr(proto, "plotly_chart"):
            raw_spec = proto.plotly_chart.spec
        assert isinstance(raw_spec, str) and raw_spec
        specs.append(json.loads(raw_spec))
    return specs


def _expander(at: AppTest, label: str) -> Any:
    return next(exp for exp in at.expander if exp.label == label)


def _page_text(at: AppTest) -> str:
    parts: list[str] = []

    def walk(node: Any) -> None:
        proto = getattr(node, "proto", None)
        if proto is not None:
            parts.append(str(proto))
        children = getattr(node, "children", None)
        if isinstance(children, dict):
            for child in children.values():
                walk(child)

    walk(at.main)
    for table in at.dataframe:
        parts.append(table.value.to_string())
    return "\n".join(parts)


def _assert_no_secrets(at: AppTest) -> None:
    page_text = _page_text(at)
    assert PUBLISHABLE_KEY not in page_text
    assert SECRET_KEY_SENTINEL not in page_text
    assert BACKEND_BODY_SENTINEL not in page_text


def _bank_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    values_by_month = {
        "2026-04-30": ("verified_two_files", "ICAP_BM_202604.pdf"),
        "2026-05-31": ("single_file", "ICAP_BM_202605.pdf"),
        "2026-06-30": ("verified_two_files", "ICAP_BM_202606.pdf"),
    }
    bank_values = {
        ("bank_beta", "2026-04-30"): ("15.00", "12.00", "11.00", "I"),
        ("bank_beta", "2026-05-31"): ("15.50", "12.50", "11.50", "I"),
        ("bank_beta", "2026-06-30"): ("15.25", "12.25", "11.25", None),
        ("bank_alfa", "2026-04-30"): ("12.00", "10.00", "9.00", "I"),
        ("bank_alfa", "2026-05-31"): ("12.50", "10.50", "9.50", "I"),
        ("bank_alfa", "2026-06-30"): ("12.75", "10.75", "9.75", "I"),
    }
    labels = {"bank_alfa": "Banco Alfa", "bank_beta": "Banco Beta 3/"}
    for month, (status, file_name) in values_by_month.items():
        for bank_code in ("bank_alfa", "bank_beta"):
            icap, ccb, ccf, category = bank_values[(bank_code, month)]
            for indicator_code, value in (
                ("bank_icap", icap),
                ("bank_ccb", ccb),
                ("bank_ccf", ccf),
            ):
                rows.append(
                    _indicator_row(
                        indicator_code=indicator_code,
                        subject_code=bank_code,
                        subject_label=labels[bank_code],
                        period_end=month,
                        indicator_value=value,
                        verification_status=status,
                        category=category,
                        file_name=file_name,
                        locator=f"{indicator_code} page 1",
                    )
                )
    return rows


def test_default_view_is_unchanged_and_has_the_section_radio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    requests_seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        if request.url.path.endswith("/regulatory_bank_metrics_v1"):
            return _metrics_json_response(request, [_metric_row()])
        raise AssertionError(f"unexpected path: {request.url.path}")

    _install_mock_http(monkeypatch, handler)
    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert [el.label for el in at.radio] == ["Qué quieres ver"]
    assert at.radio[0].options == [
        "Indicadores de bancos",
        "Capital de los bancos",
        "SOFIPOs",
        "CETES, inflación y UDI",
    ]
    assert at.radio[0].value == "Indicadores de bancos"
    assert [el.label for el in at.selectbox] == ["Mes", "Banco"]
    assert "Créditos / depósitos" in [el.value for el in at.subheader]
    assert any("El ICAP compara el capital" in el.value for el in at.markdown) is False
    assert len(requests_seen) == 1
    assert requests_seen[0].url.path.endswith("/regulatory_bank_metrics_v1")


def test_bank_capital_view_table_warning_single_file_chart_and_lineage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at, requests = _run_indicator_view(monkeypatch, VIEW_BANK_CAPITAL, _bank_rows())

    indicator_requests = [
        request
        for request in requests
        if request.url.path.endswith("/official_indicators_v1")
    ]
    assert len(indicator_requests) == 1
    assert indicator_requests[0].url.params["indicator_code"] == (
        "in.(bank_icap,bank_ccb,bank_ccf)"
    )
    # The default view's metrics table may be empty; this view still works.
    assert any(
        request.url.path.endswith("/regulatory_bank_metrics_v1") for request in requests
    )

    assert any(
        el.value == "El ICAP compara el capital de un banco con los riesgos que toma. "
        "El mínimo es 10.5%."
        for el in at.markdown
    )
    assert [el.label for el in at.selectbox] == ["Mes", "Banco"]
    assert at.selectbox[0].options == ["junio 2026", "mayo 2026", "abril 2026"]
    assert at.selectbox[1].options == ["Banco Alfa", "Banco Beta"]

    table = at.dataframe[0].value
    assert list(table.columns) == [
        "Banco",
        "ICAP",
        "Capital básico (CCB)",
        "Capital fundamental (CCF)",
        "Categoría",
        "Comprobación",
    ]
    assert list(table["Banco"]) == ["Banco Alfa", "Banco Beta"]
    assert list(table["ICAP"]) == ["12.75%", "15.25%"]
    assert list(table["Capital básico (CCB)"]) == ["10.75%", "12.25%"]
    assert list(table["Capital fundamental (CCF)"]) == ["9.75%", "11.25%"]
    assert list(table["Categoría"]) == ["I", "Sin dato"]
    assert list(table["Comprobación"]) == [
        "Dos archivos coinciden",
        "Dos archivos coinciden",
    ]
    assert not at.warning

    spec = _plotly_specs(at)[0]
    shape = spec["layout"]["shapes"][0]
    assert shape["type"] == "line"
    assert shape["y0"] == 10.5 and shape["y1"] == 10.5
    assert shape["line"]["dash"] == "dash"
    single_trace = next(
        trace for trace in spec["data"] if trace.get("name") == "Un solo archivo"
    )
    assert single_trace["mode"] == "markers"
    assert single_trace["marker"]["symbol"] == "circle-open"
    assert single_trace["x"] == ["mayo 2026"]
    assert single_trace["y"] == [12.5]
    assert spec["layout"]["showlegend"] is True
    line_trace = spec["data"][0]
    assert line_trace["y"] == [12.0, 12.5, 12.75]
    assert at.caption[-2].value == "Meses con un solo archivo: 1."
    assert at.caption[-1].value == (
        "Fuente: CNBV. No es una publicación oficial de la CNBV."
    )

    lineage = _expander(at, "De dónde sale")
    lineage_table = lineage.dataframe[0].value
    assert list(lineage_table["Archivo"]) == [
        "ICAP_BM_202606.pdf",
        "ICAP_BM_202606.pdf",
        "ICAP_BM_202606.pdf",
    ]
    assert list(lineage_table["Posición"]) == [
        "bank_ccb page 1",
        "bank_ccf page 1",
        "bank_icap page 1",
    ]

    # Selecting the single_file month shows the visible warning and marks rows.
    at.selectbox[0].select("mayo 2026").run()
    assert not at.exception
    assert [el.value for el in at.warning] == [
        "Los datos de este mes salen de un solo archivo de la CNBV. "
        "No pudimos compararlos con un segundo archivo."
    ]
    may_table = at.dataframe[0].value
    assert list(may_table["Comprobación"]) == ["Un solo archivo", "Un solo archivo"]
    _assert_no_secrets(at)


def test_sofipo_view_warnings_missing_values_history_and_lineage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: list[dict[str, Any]] = []
    companies = {
        "027001": "Alfa",
        "027002": "Beta",
        "027003": "Gamma *Norte 3/",
        "027004": "Delta",
        "027005": "Épsilon",
        "027006": "Zeta",
        "027007": "Eta",
    }
    june_values = {
        "027001": ("150.00", "verified", "I", None),
        "027002": ("131.00", "verified", "I", None),
        "027003": ("125.00", "verified", "I", None),
        "027004": ("99.00", "verified", None, None),
        "027005": (None, "not_available", None, "requirement=0"),
        "027006": (None, "not_verified", None, "nicap_row_check_failed"),
    }
    may_values = {
        "027001": ("200.00", "verified", "I", None),
        "027002": ("140.00", "verified", "I", None),
        "027003": ("135.00", "verified", "I", None),
        "027004": ("150.00", "verified", "I", None),
        "027005": (None, "not_available", None, "requirement=0"),
        "027006": (None, "not_verified", None, "nicap_row_check_failed"),
        "027007": ("220.00", "verified", "I", None),
    }
    for month, values in (("2026-06-30", june_values), ("2026-05-31", may_values)):
        for code, (value, status, category, reason) in values.items():
            rows.append(
                _indicator_row(
                    indicator_code="sofipo_nicap",
                    subject_code=code,
                    subject_label=companies[code],
                    period_end=month,
                    indicator_value=value,
                    verification_status=status,
                    category=category,
                    status_reason=reason,
                    file_name=f"ICAP_SOFIPOS_{month[:7].replace('-', '')}.pdf",
                    locator=f"{code} row",
                )
            )

    # Historical series ends in May 2026 while NICAP reaches June 2026.
    for code_label in (("027001", "Alfa"), ("027003", "Gamma *Norte")):
        code, label = code_label
        for indicator_code, unit, values in (
            ("sofipo_total_assets", "MXN", ("2000000000", "2500000000")),
            ("sofipo_traditional_deposits", "MXN", ("1500000000", "1600000000")),
            ("sofipo_net_income_ytd", "MXN", ("100000000", "-50000000")),
        ):
            for month, value in zip(
                ("2026-04-30", "2026-05-31"), values, strict=True
            ):
                rows.append(
                    _indicator_row(
                        indicator_code=indicator_code,
                        subject_code=code,
                        subject_label=label,
                        period_end=month,
                        indicator_value=value,
                        unit_code=unit,
                        verification_status="verified",
                        category=None,
                        file_name="SH_Sofipos.xlsm",
                        locator=f"{indicator_code} {code} {month}",
                    )
                )

    at, requests = _run_indicator_view(monkeypatch, VIEW_SOFIPOS, rows)
    indicator_request = next(
        request
        for request in requests
        if request.url.path.endswith("/official_indicators_v1")
    )
    assert indicator_request.url.params["indicator_code"] == (
        "in.(sofipo_nicap,sofipo_total_assets,sofipo_traditional_deposits,"
        "sofipo_net_income_ytd)"
    )
    assert any(
        el.value
        == "El NICAP compara el capital de una SOFIPO con el mínimo que pide la ley. "
        "Con 131% o más está en categoría 1. Abajo de 100% no cumple el mínimo."
        for el in at.markdown
    )
    assert at.selectbox[0].options == ["junio 2026", "mayo 2026"]
    warning_text = at.warning[0].value
    assert "abajo de 131%" in warning_text
    assert "Delta" in warning_text
    assert "Gamma \\*Norte" in warning_text

    page_md = "\n".join(el.value for el in at.markdown)
    assert "SOFIPOs sin número publicado:" in page_md
    assert "Épsilon (La CNBV no publica el dato)" in page_md
    assert "Zeta (No pudimos comprobar el dato)" in page_md
    assert "Ya no aparecen en la lista de la CNBV: Eta." in page_md

    table = at.dataframe[0].value
    assert list(table.columns) == ["SOFIPO", "NICAP", "Categoría", "Estado"]
    assert set(table["SOFIPO"]) == {
        "Alfa",
        "Beta",
        "Gamma *Norte",
        "Delta",
        "Épsilon",
        "Zeta",
    }
    by_name = {row["SOFIPO"]: row for row in table.to_dict("records")}
    assert by_name["Alfa"]["NICAP"] == "150.00%"
    assert by_name["Alfa"]["Estado"] == "En categoría 1"
    assert by_name["Beta"]["NICAP"] == "131.00%"
    assert by_name["Beta"]["Estado"] == "En categoría 1"
    assert by_name["Gamma *Norte"]["NICAP"] == "125.00%"
    assert by_name["Gamma *Norte"]["Estado"] == "Abajo de 131%"
    assert by_name["Delta"]["NICAP"] == "99.00%"
    assert by_name["Delta"]["Estado"] == "Abajo del mínimo"
    assert by_name["Delta"]["Categoría"] == "Sin dato"
    assert by_name["Épsilon"]["NICAP"] == "Sin dato"
    assert by_name["Épsilon"]["Estado"] == "La CNBV no publica el dato"
    assert by_name["Zeta"]["NICAP"] == "Sin dato"
    assert by_name["Zeta"]["Estado"] == "No pudimos comprobar el dato"

    specs = _plotly_specs(at)
    assert len(specs) == 2
    nicap_spec = specs[0]
    nicap_shape = nicap_spec["layout"]["shapes"][0]
    assert nicap_shape["y0"] == 131.0 and nicap_shape["y1"] == 131.0
    assert nicap_shape["line"]["dash"] == "dash"
    assert nicap_spec["data"][0]["y"] == [200.0, 150.0]
    assert "Meses abajo de 131%: 0 de 2 meses con dato." in page_md
    history_spec = specs[1]
    assert history_spec["data"][0]["y"] == [2000.0, 2500.0]
    assert history_spec["layout"]["yaxis"]["title"]["text"] == "Millones de pesos"
    assert "Esta historia termina en mayo 2026." in [
        el.value for el in at.caption
    ]

    at.selectbox[1].select("Delta").run()
    assert not at.exception
    delta_page = "\n".join(el.value for el in at.markdown)
    assert "Meses abajo de 131%: 1 de 2 meses con dato." in delta_page

    at.selectbox[1].select("Alfa").run()
    assert not at.exception
    history_options = at.selectbox[2].options
    assert history_options == ["Activos", "Depósitos", "Resultado del año"]
    at.selectbox[2].select("Resultado del año").run()
    assert not at.exception
    result_spec = _plotly_specs(at)[1]
    assert result_spec["data"][0]["y"] == [100.0, -50.0]

    lineage = _expander(at, "De dónde sale")
    lineage_table = lineage.dataframe[0].value
    assert "ICAP_SOFIPOS_202606.pdf" in list(lineage_table["Archivo"])

    # Oldest month has no company below 131% and no previous month list.
    at.selectbox[0].select("mayo 2026").run()
    assert not at.exception
    assert not at.warning
    may_page = "\n".join(el.value for el in at.markdown)
    assert (
        "Ninguna SOFIPO con dato publicado tiene NICAP abajo de 131% en este mes."
        in may_page
    )
    assert "Ya no aparecen en la lista de la CNBV" not in may_page
    assert at.caption[-1].value == (
        "Fuente: CNBV. No es una publicación oficial de la CNBV."
    )
    _assert_no_secrets(at)


def test_cetes_inflation_udi_view_tiles_selector_chart_and_lineage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _indicator_row(
            indicator_code="cetes_28d",
            subject_code="mexico",
            subject_label="México",
            period_end="2026-06-04",
            indicator_value="9.75",
            verification_status="reported",
            category=None,
            file_name="banxico.json",
            locator="2026-06-04",
        ),
        _indicator_row(
            indicator_code="cetes_28d",
            subject_code="mexico",
            subject_label="México",
            period_end="2026-06-11",
            indicator_value="10.00",
            verification_status="reported",
            category=None,
            file_name="banxico.json",
            locator="2026-06-11",
        ),
        _indicator_row(
            indicator_code="annual_inflation",
            subject_code="mexico",
            subject_label="México",
            period_end="2026-05-01",
            indicator_value="4.5000000000000000",
            verification_status="calculated",
            category=None,
            file_name="banxico.json",
            locator="2026-05-01",
        ),
        _indicator_row(
            indicator_code="annual_inflation",
            subject_code="mexico",
            subject_label="México",
            period_end="2026-06-01",
            indicator_value="5.2500000000000000",
            verification_status="calculated",
            category=None,
            file_name="banxico.json",
            locator="2026-06-01",
        ),
        _indicator_row(
            indicator_code="udi",
            subject_code="mexico",
            subject_label="México",
            period_end="2026-06-01",
            indicator_value="8.123456",
            unit_code="MXN_per_UDI",
            verification_status="reported",
            category=None,
            file_name="banxico.json",
            locator="2026-06-01",
        ),
        _indicator_row(
            indicator_code="udi",
            subject_code="mexico",
            subject_label="México",
            period_end="2026-06-02",
            indicator_value="8.133456",
            unit_code="MXN_per_UDI",
            verification_status="reported",
            category=None,
            file_name="banxico.json",
            locator="2026-06-02",
        ),
    ]
    at, requests = _run_indicator_view(monkeypatch, VIEW_CETES, rows)
    indicator_request = next(
        request
        for request in requests
        if request.url.path.endswith("/official_indicators_v1")
    )
    assert indicator_request.url.params["indicator_code"] == (
        "in.(cetes_28d,annual_inflation,udi)"
    )

    metrics = [(metric.label, metric.value) for metric in at.metric]
    assert metrics == [
        ("CETES 28 días", "10.00%"),
        ("Inflación anual", "5.25%"),
        ("UDI", "8.133456 MXN por UDI"),
    ]
    page_text = _page_text(at)
    assert "Al 11 de junio de 2026" in page_text
    assert "Al 1 de junio de 2026" in page_text
    assert "Al 2 de junio de 2026" in page_text
    assert "Fuente: Banco de México (SIE). La inflación anual la calculamos con el INPC." in [
        el.value for el in at.caption
    ]
    assert [el.label for el in at.selectbox] == ["Indicador"]
    assert at.selectbox[0].options == ["CETES 28 días", "Inflación anual", "UDI"]

    first_spec = _plotly_specs(at)[0]
    assert first_spec["data"][0]["x"] == ["4 de junio de 2026", "11 de junio de 2026"]
    assert first_spec["data"][0]["y"] == [9.75, 10.0]
    assert first_spec["layout"]["yaxis"]["ticksuffix"] == "%"

    at.selectbox[0].select("Inflación anual").run()
    assert not at.exception
    inflation_spec = _plotly_specs(at)[0]
    assert inflation_spec["data"][0]["y"] == [4.5, 5.25]
    assert inflation_spec["layout"]["yaxis"]["ticksuffix"] == "%"

    at.selectbox[0].select("UDI").run()
    assert not at.exception
    udi_spec = _plotly_specs(at)[0]
    assert udi_spec["data"][0]["y"] == [8.123456, 8.133456]
    assert udi_spec["layout"]["yaxis"]["title"]["text"] == "MXN por UDI"

    lineage = _expander(at, "De dónde sale")
    lineage_table = lineage.dataframe[0].value
    assert list(lineage_table["Archivo"]) == ["banxico.json"]
    assert list(lineage_table["Posición"]) == ["2026-06-02"]
    _assert_no_secrets(at)


@pytest.mark.parametrize("view", [VIEW_BANK_CAPITAL, VIEW_SOFIPOS, VIEW_CETES])
def test_indicator_view_no_rows_shows_info(
    monkeypatch: pytest.MonkeyPatch, view: str
) -> None:
    at, requests = _run_indicator_view(monkeypatch, view, [])
    assert [el.value for el in at.info] == [
        "Todavía no hay datos publicados de esta sección."
    ]
    assert not at.dataframe
    assert not at.get("plotly_chart")
    assert any(
        request.url.path.endswith("/official_indicators_v1") for request in requests
    )


def test_indicator_view_error_is_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/regulatory_bank_metrics_v1"):
            return _empty_response(request)
        return httpx.Response(
            500,
            content=BACKEND_BODY_SENTINEL.encode(),
            request=request,
        )

    _install_mock_http(monkeypatch, handler)
    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    at.radio[0].set_value(VIEW_BANK_CAPITAL).run()

    assert not at.exception
    assert [el.value for el in at.error] == [
        "No fue posible cargar los indicadores publicados en este momento. "
        "Intenta de nuevo más tarde."
    ]
    assert not at.metric
    assert not at.get("plotly_chart")
    _assert_no_secrets(at)
