"""Streamlit AppTest tests for the Spanish public banking dashboard."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from mx_bank_monitor.config.loader import load_analytics_document
from mx_bank_monitor.config.models import (
    analytics_definition_hash,
    percentile_definition_hash,
)
from mx_bank_monitor.dashboard import data as dashboard_data
from mx_bank_monitor.dashboard.data import DEFAULT_ANALYTICS_PATH, LOW_AMOUNT_TEXT_ES
from mx_bank_monitor.settings import get_settings

APP_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "mx_bank_monitor"
    / "dashboard"
    / "app.py"
)
BASE_URL = "https://project.supabase.test"
PUBLISHABLE_KEY = "sb_publishable_dashboard_test_key"
SECRET_KEY_SENTINEL = "sb_secret_MUST_NEVER_APPEAR_ON_PAGE"
DATABASE_URL_SENTINEL = "postgresql://user:SUPER_SECRET_DB_PASS@db.invalid:5432/postgres"
BACKEND_BODY_SENTINEL = "PRIVATE_BACKEND_ERROR_BODY_999"
SAMPLE_SHA = "b" * 64


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Run in an empty directory so .env is never read, and reset settings/Streamlit caches."""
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


def _row(
    *,
    metric_code: str = "loans_to_deposits",
    metric_label: str = "Loans to deposits",
    institution_code: str,
    institution_label: str,
    period_end: str,
    observation_id: int,
    metric_value: str,
    comparability: str = "EXACT",
    metric_definition_version: int = 1,
    reporting_scope_code: str = "individual_legal_entity",
    reporting_scope_label: str = "Individual legal entity",
) -> dict[str, Any]:
    return {
        "metric_code": metric_code,
        "institution_code": institution_code,
        "period_end": period_end,
        "metric_observation_id": observation_id,
        "metric_definition_version": metric_definition_version,
        "metric_label": metric_label,
        "methodology_description": "Divide gross loans by traditional deposits.",
        "institution_label": institution_label,
        "reporting_scope_code": reporting_scope_code,
        "reporting_scope_label": reporting_scope_label,
        "metric_value": metric_value,
        "output_unit_code": "ratio",
        "display_format": "percent",
        "display_decimal_places": 2,
        "comparability": comparability,
        "inputs": [
            {
                "role": "denominator",
                "concept_code": "traditional_deposits",
                "value": "2227046642402.02",
                "unit_code": "MXN",
                "comparability": comparability,
                "mapping_version": 1,
                "reported_fact_id": observation_id * 10 + 1,
                "accepted_by": "SYSTEM_POLICY",
                "accepted_at": "2026-06-30T15:00:00+00:00",
                "registration_code": "040001",
                "source_concept_code": "40100001",
                "source_code": "cnbv_portfolio",
                "source_url": "https://portafolioinfdoctos.cnbv.gob.mx/datos.zip",
                "source_sha256": SAMPLE_SHA,
                "source_first_observed_at": "2026-06-30T14:00:00+00:00",
                "source_locator": {"member": "sh_datos_40.csv", "line": 10},
            },
            {
                "role": "numerator",
                "concept_code": "gross_loans",
                "value": "2196534521928.73",
                "unit_code": "MXN",
                "comparability": comparability,
                "mapping_version": 1,
                "reported_fact_id": observation_id * 10 + 2,
                "accepted_by": "HUMAN",
                "accepted_at": "2026-06-30T16:00:00+00:00",
                "registration_code": "040001",
                "source_concept_code": "40100002",
                "source_code": "cnbv_portfolio",
                "source_url": "https://portafolioinfdoctos.cnbv.gob.mx/datos.zip",
                "source_sha256": SAMPLE_SHA,
                "source_first_observed_at": "2026-06-30T14:00:00+00:00",
                "source_locator": {"member": "sh_datos_40.csv", "line": 11},
            },
        ],
        "calculated_at": "2026-06-30T18:00:00+00:00",
        "published_at": "2026-06-30T18:30:00+00:00",
    }


def _json_response(request: httpx.Request, rows: list[dict[str, Any]]) -> httpx.Response:
    if not rows:
        return httpx.Response(
            200,
            content=b"[]",
            headers={"Content-Range": "*/0"},
            request=request,
        )
    items: list[str] = []
    for row in rows:
        placeholder = "__EXACT_NUM__"
        raw_num = str(row["metric_value"])
        encoded = json.dumps({**row, "metric_value": placeholder}).replace(
            f'"{placeholder}"', raw_num
        )
        items.append(encoded)
    body = ("[" + ",".join(items) + "]").encode("utf-8")
    return httpx.Response(
        200,
        content=body,
        headers={"Content-Range": f"0-{len(rows) - 1}/{len(rows)}"},
        request=request,
    )


def _collect_page_text(at: AppTest) -> str:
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


def _assert_no_secrets(at: AppTest) -> None:
    page_text = _collect_page_text(at)
    for forbidden in (
        PUBLISHABLE_KEY,
        SECRET_KEY_SENTINEL,
        DATABASE_URL_SENTINEL,
        "SUPER_SECRET_DB_PASS",
        BACKEND_BODY_SENTINEL,
    ):
        assert forbidden not in page_text


def test_app_not_configured_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MBM_SUPABASE_SECRET_KEY", SECRET_KEY_SENTINEL)
    monkeypatch.setenv("MBM_DATABASE_URL", DATABASE_URL_SENTINEL)

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert [el.value for el in at.title] == ["Monitor Bancario"]
    assert [el.value for el in at.caption] == [
        "Indicadores con datos públicos de la CNBV y del Banco de México. "
        "No es una publicación oficial de la CNBV ni del Banco de México."
    ]
    assert len(at.info) == 1
    assert "configurado" in at.info[0].value.lower()
    assert not at.metric
    assert not at.get("plotly_chart")
    _assert_no_secrets(at)


def test_app_load_failed_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)
    monkeypatch.setenv("MBM_SUPABASE_SECRET_KEY", SECRET_KEY_SENTINEL)
    monkeypatch.setenv("MBM_DATABASE_URL", DATABASE_URL_SENTINEL)
    _install_mock_http(
        monkeypatch,
        lambda req: httpx.Response(503, content=BACKEND_BODY_SENTINEL.encode(), request=req),
    )

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert len(at.error) == 1
    assert "no fue posible cargar" in at.error[0].value.lower()
    assert not at.metric
    _assert_no_secrets(at)


def test_app_refuses_secret_key_without_network_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", SECRET_KEY_SENTINEL)
    monkeypatch.setenv("MBM_DATABASE_URL", DATABASE_URL_SENTINEL)
    requests = _install_mock_http(
        monkeypatch,
        lambda req: _json_response(req, []),
    )

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert requests == []
    assert len(at.error) == 1
    _assert_no_secrets(at)


def test_app_empty_published_data_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)
    monkeypatch.setenv("MBM_SUPABASE_SECRET_KEY", SECRET_KEY_SENTINEL)
    monkeypatch.setenv("MBM_DATABASE_URL", DATABASE_URL_SENTINEL)
    _install_mock_http(monkeypatch, lambda req: _json_response(req, []))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert len(at.info) == 1
    assert "no hay datos publicados" in at.info[0].value.lower()
    assert not at.metric
    assert not at.get("plotly_chart")
    _assert_no_secrets(at)


def test_app_normal_data_with_missing_bank_proxy_and_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)
    monkeypatch.setenv("MBM_SUPABASE_SECRET_KEY", SECRET_KEY_SENTINEL)
    monkeypatch.setenv("MBM_DATABASE_URL", DATABASE_URL_SENTINEL)

    dataset = [
        # Banco Alfa: Apr + gap in May + Jun (EXACT)
        _row(
            institution_code="bank_alpha",
            institution_label="Banco Alfa",
            period_end="2026-04-30",
            observation_id=1,
            metric_value="0.910000000000000000",
        ),
        _row(
            institution_code="bank_alpha",
            institution_label="Banco Alfa",
            period_end="2026-06-30",
            observation_id=2,
            metric_value="0.986299289879092689",
        ),
        # Banco Beta: Apr + May + Jun (PROXY)
        _row(
            institution_code="bank_beta",
            institution_label="Banco Beta",
            period_end="2026-04-30",
            observation_id=3,
            metric_value="0.800000000000000000",
        ),
        _row(
            institution_code="bank_beta",
            institution_label="Banco Beta",
            period_end="2026-05-31",
            observation_id=4,
            metric_value="0.810000000000000000",
        ),
        _row(
            institution_code="bank_beta",
            institution_label="Banco Beta",
            period_end="2026-06-30",
            observation_id=5,
            metric_value="0.812340000000000000",
            comparability="PROXY",
        ),
        # Banco Delta: single month only (Jun, HARMONIZED)
        _row(
            institution_code="bank_delta",
            institution_label="Banco Delta",
            period_end="2026-06-30",
            observation_id=6,
            metric_value="0.750000000000000000",
            comparability="HARMONIZED",
        ),
        # Banco Gamma: Apr + May only (missing in Jun)
        _row(
            institution_code="bank_gamma",
            institution_label="Banco Gamma",
            period_end="2026-04-30",
            observation_id=7,
            metric_value="0.650000000000000000",
        ),
        _row(
            institution_code="bank_gamma",
            institution_label="Banco Gamma",
            period_end="2026-05-31",
            observation_id=8,
            metric_value="0.660000000000000000",
        ),
    ]
    requests = _install_mock_http(monkeypatch, lambda req: _json_response(req, dataset))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert len(requests) == 1
    assert requests[0].headers["apikey"] == PUBLISHABLE_KEY
    assert "authorization" not in requests[0].headers

    assert [el.value for el in at.title] == ["Monitor Bancario"]
    captions = [el.value for el in at.caption]
    assert captions[0] == (
        "Indicadores con datos públicos de la CNBV y del Banco de México. "
        "No es una publicación oficial de la CNBV ni del Banco de México."
    )
    assert captions[1].startswith("Datos consultados: ")
    assert "sin ningún valor publicado no aparece" in captions[2]
    assert [el.label for el in at.selectbox] == ["Mes", "Banco"]
    assert at.selectbox[0].options == ["junio 2026", "mayo 2026", "abril 2026"]
    assert at.selectbox[0].value == "junio 2026"
    assert "Créditos / depósitos" in [el.value for el in at.subheader]

    assert [(m.label, m.value) for m in at.metric] == [
        ("Mes", "junio 2026"),
        ("Bancos con dato publicado", "3 de 4"),
        ("Alcance", "Banco individual"),
    ]

    specs = _plotly_specs(at)
    assert len(specs) == 2

    bar_spec = specs[0]
    bar_trace = bar_spec["data"][0]
    assert bar_trace["type"] == "bar"
    assert bar_trace["orientation"] == "h"
    assert bar_trace["marker"]["color"] == "#2a78d6"
    assert bar_trace["y"] == ["Banco Delta", "Banco Alfa"]
    assert bar_trace["text"] == ["75.00%", "98.63%"]
    assert bar_spec["layout"]["showlegend"] is False

    line_spec = specs[1]
    line_trace = line_spec["data"][0]
    assert line_trace["mode"] == "lines+markers"
    assert line_trace["connectgaps"] is False
    assert line_trace["x"] == ["abril 2026", "mayo 2026", "junio 2026"]
    assert line_trace["y"][1] is None
    assert line_spec["layout"]["yaxis"]["ticksuffix"] == "%"

    markdown_text = "\n".join(el.value for el in at.markdown)
    assert "Banco Beta: 81.23% (aproximado)" in markdown_text
    assert "Sin dato publicado para este mes: Banco Gamma." in markdown_text

    assert [exp.label for exp in at.expander] == [
        "Revisiones no evaluadas",
        "Definiciones de alertas y descomposición",
        "Definición del ranking",
        "De dónde sale este dato",
    ]
    lineage = _expander(at, "De dónde sale este dato")
    expander_md = "\n".join(el.value for el in lineage.markdown)
    assert "Banco individual" in expander_md
    assert "Exacta" in expander_md
    assert "Divide gross loans by traditional deposits." in expander_md
    assert "2026-06-30 12:00:00 (Ciudad de México)" in expander_md
    assert "2026-06-30 12:30:00 (Ciudad de México)" in expander_md

    inputs_df = lineage.dataframe[0].value
    assert list(inputs_df["Concepto"]) == [
        "Captación tradicional",
        "Cartera de crédito bruta",
    ]
    assert list(inputs_df["Valor"]) == [
        "2,227,046,642,402.02 MXN",
        "2,196,534,521,928.73 MXN",
    ]
    assert list(inputs_df["Aceptado por"]) == ["Regla automática", "Persona"]
    assert list(inputs_df["SHA-256"]) == [SAMPLE_SHA, SAMPLE_SHA]

    month_df = at.dataframe[-1].value
    assert "0.986299289879092689" in list(month_df["Valor exacto"])
    assert len(at.get("download_button")) == 1
    _assert_no_secrets(at)

    # Single-month bank: show the value and no line chart.
    at.selectbox[1].select("Banco Delta").run()
    assert not at.exception
    assert len(_plotly_specs(at)) == 1
    assert "75.00%" in "\n".join(el.value for el in at.markdown)
    assert "Armonizada" in "\n".join(
        el.value for el in _expander(at, "De dónde sale este dato").markdown
    )
    _assert_no_secrets(at)

    # PROXY bank in the selected month shows "Aproximada" in the expander.
    at.selectbox[1].select("Banco Beta").run()
    assert not at.exception
    beta_lineage = _expander(at, "De dónde sale este dato")
    assert "Aproximada" in "\n".join(el.value for el in beta_lineage.markdown)
    assert list(beta_lineage.dataframe[0].value["Comparabilidad"]) == ["Aproximada"] * 2
    # Its approximate month is a gap in the line and is named in text.
    assert [value is None for value in _plotly_specs(at)[1]["data"][0]["y"]] == [False, False, True]
    assert "Valores aproximados, no comparables con los demás: junio 2026 81.23%." in [
        el.value for el in at.markdown
    ]
    _assert_no_secrets(at)

    # Missing bank in the selected month shows an honest notice inside the expander.
    at.selectbox[1].select("Banco Gamma").run()
    assert not at.exception
    assert any(
        "Sin dato publicado" in el.value for el in _expander(at, "De dónde sale este dato").info
    )
    _assert_no_secrets(at)


def test_app_multiple_indicators_and_unknown_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)
    dataset = [
        _row(
            metric_code="loans_to_deposits",
            institution_code="bank_alpha",
            institution_label="Banco Alfa",
            period_end="2026-06-30",
            observation_id=1,
            metric_value="0.95",
        ),
        _row(
            metric_code="custom_ratio",
            metric_label="Custom Ratio",
            institution_code="bank_alpha",
            institution_label="Banco Alfa",
            period_end="2026-06-30",
            observation_id=2,
            metric_value="0.42",
            reporting_scope_code="custom_scope",
            reporting_scope_label="Custom Scope",
        ),
    ]
    _install_mock_http(monkeypatch, lambda req: _json_response(req, dataset))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert [el.label for el in at.selectbox] == ["Indicador", "Mes", "Banco"]
    assert at.selectbox[0].options == ["Custom Ratio", "Créditos / depósitos"]
    assert ("Alcance", "Custom Scope") in [(m.label, m.value) for m in at.metric]

    at.selectbox[0].select("Créditos / depósitos").run()
    assert not at.exception
    assert ("Alcance", "Banco individual") in [(m.label, m.value) for m in at.metric]


def test_app_market_share_shows_coverage_sentence_and_denominator_institution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)

    def share_row(
        *,
        institution_code: str,
        institution_label: str,
        period_end: str,
        observation_id: int,
        metric_value: str,
    ) -> dict[str, Any]:
        row = _row(
            metric_code="loans_market_share",
            metric_label="Loan market share",
            institution_code=institution_code,
            institution_label=institution_label,
            period_end=period_end,
            observation_id=observation_id,
            metric_value=metric_value,
        )
        row["inputs"][0]["concept_code"] = "gross_loans"
        row["inputs"][0]["institution_code"] = "banca_multiple_total"
        row["inputs"][0]["period_end"] = period_end
        row["inputs"][0]["registration_code"] = "5"
        row["inputs"][1]["institution_code"] = institution_code
        row["inputs"][1]["period_end"] = period_end
        return row

    dataset = [
        share_row(
            institution_code="bank_alpha",
            institution_label="Banco Alfa",
            period_end="2026-05-31",
            observation_id=1,
            metric_value="0.200040000000000000",
        ),
        share_row(
            institution_code="bank_beta",
            institution_label="Banco Beta",
            period_end="2026-05-31",
            observation_id=2,
            metric_value="0.150040000000000000",
        ),
        share_row(
            institution_code="bank_alpha",
            institution_label="Banco Alfa",
            period_end="2026-06-30",
            observation_id=3,
            metric_value="0.210000000000000000",
        ),
    ]
    _install_mock_http(monkeypatch, lambda req: _json_response(req, dataset))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    assert not at.exception
    assert "Participación en cartera de crédito" in [el.value for el in at.subheader]

    june_md = "\n".join(el.value for el in at.markdown)
    assert "falta al menos un banco cubierto" in june_md
    assert "concentran en conjunto" not in june_md

    inputs_df = _expander(at, "De dónde sale este dato").dataframe[0].value
    assert list(inputs_df["Institución"]) == ["Total Banca Múltiple", "Banco Alfa"]

    at.selectbox[0].select("mayo 2026").run()
    assert not at.exception
    may_md = "\n".join(el.value for el in at.markdown)
    assert (
        "Los bancos cubiertos concentran en conjunto el 35.01% del sistema en este mes."
        in may_md
    )


def test_app_growth_negative_values_input_months_and_historical_percentile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)

    def growth_row(
        *,
        institution_code: str,
        institution_label: str,
        period_end: str,
        base_period_end: str,
        observation_id: int,
        metric_value: str,
    ) -> dict[str, Any]:
        row = _row(
            metric_code="loans_yoy_growth",
            metric_label="Loan growth, 12 months",
            institution_code=institution_code,
            institution_label=institution_label,
            period_end=period_end,
            observation_id=observation_id,
            metric_value=metric_value,
        )
        row["methodology_description"] = (
            "Percentage change in gross loans in nominal pesos, not adjusted for inflation."
        )
        row["inputs"][0]["role"] = "base"
        row["inputs"][0]["concept_code"] = "gross_loans"
        row["inputs"][0]["institution_code"] = institution_code
        row["inputs"][0]["period_end"] = base_period_end
        row["inputs"][1]["role"] = "current"
        row["inputs"][1]["concept_code"] = "gross_loans"
        row["inputs"][1]["institution_code"] = institution_code
        row["inputs"][1]["period_end"] = period_end
        return row

    # 14 observations for Banco Alfa from Apr 2025 to Jun 2026 with Aug 2025 missing (gap).
    alpha_months = [
        ("2025-04-30", "2024-04-30", "0.010000000000000000"),
        ("2025-05-31", "2024-05-31", "0.020000000000000000"),
        ("2025-06-30", "2024-06-30", "0.030000000000000000"),
        ("2025-07-31", "2024-07-31", "0.040000000000000000"),
        ("2025-09-30", "2024-09-30", "0.050000000000000000"),
        ("2025-10-31", "2024-10-31", "0.060000000000000000"),
        ("2025-11-30", "2024-11-30", "0.070000000000000000"),
        ("2025-12-31", "2024-12-31", "0.080000000000000000"),
        ("2026-01-31", "2025-01-31", "0.090000000000000000"),
        ("2026-02-28", "2025-02-28", "0.100000000000000000"),
        ("2026-03-31", "2025-03-31", "0.110000000000000000"),
        ("2026-04-30", "2025-04-30", "0.120000000000000000"),
        ("2026-05-31", "2025-05-31", "0.130000000000000000"),
        ("2026-06-30", "2025-06-30", "0.140000000000000000"),
    ]
    dataset = [
        growth_row(
            institution_code="bank_alpha",
            institution_label="Banco Alfa",
            period_end=period,
            base_period_end=base_period,
            observation_id=index + 1,
            metric_value=value,
        )
        for index, (period, base_period, value) in enumerate(alpha_months)
    ]
    dataset.extend(
        [
            growth_row(
                institution_code="bank_beta",
                institution_label="Banco Beta",
                period_end="2026-05-31",
                base_period_end="2025-05-31",
                observation_id=50,
                metric_value="0.025000000000000000",
            ),
            growth_row(
                institution_code="bank_beta",
                institution_label="Banco Beta",
                period_end="2026-06-30",
                base_period_end="2025-06-30",
                observation_id=51,
                metric_value="-0.052300000000000000",
            ),
        ]
    )
    _install_mock_http(monkeypatch, lambda req: _json_response(req, dataset))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert "Crecimiento anual de cartera" in [el.value for el in at.subheader]

    page_md = "\n".join(el.value for el in at.markdown)
    assert "Crecimiento nominal" in page_md
    assert "sin ajuste por inflación" in page_md
    # 14 observations, target is highest: (13 + 0.5) / 14 * 100 = 96.428... -> 96.4
    assert "Percentil histórico: 96.4 (14 de 36 meses;" in page_md
    assert "su propia historia, no con otros bancos" in page_md
    assert "Meses sin dato dentro de la ventana histórica: agosto 2025." in page_md

    specs = _plotly_specs(at)
    bar_spec = specs[0]
    assert bar_spec["data"][0]["y"] == ["Banco Beta", "Banco Alfa"]
    assert bar_spec["data"][0]["text"] == ["-5.23%", "14.00%"]
    assert bar_spec["data"][0]["x"][0] < 0
    assert bar_spec["layout"]["xaxis"]["zeroline"] is True
    assert bar_spec["layout"]["xaxis"]["range"][0] < min(bar_spec["data"][0]["x"]) - 3

    month_df = at.dataframe[-1].value
    assert "-5.23%" in list(month_df["Valor"])
    assert "-0.052300000000000000" in list(month_df["Valor exacto"])

    definition = load_analytics_document(DEFAULT_ANALYTICS_PATH).percentiles[0]
    expected_hash_prefix = percentile_definition_hash(definition)[:12]
    lineage = _expander(at, "De dónde sale este dato")
    expander_md = "\n".join(el.value for el in lineage.markdown)
    assert f"historical_percentile v1 (hash `{expected_hash_prefix}`)" in expander_md
    assert "agosto 2025" in expander_md

    inputs_df = lineage.dataframe[0].value
    assert list(inputs_df["Mes"]) == ["junio 2025", "junio 2026"]

    ranking_df = at.dataframe[0].value
    assert list(ranking_df["Posición"]) == [1, 2]
    assert list(ranking_df["Banco"]) == ["Banco Alfa", "Banco Beta"]
    assert list(ranking_df["Valor"]) == ["14.00%", "-5.23%"]

    # Switch to Banco Beta: negative line chart point and not_enough_history percentile text.
    at.selectbox[1].select("Banco Beta").run()
    assert not at.exception
    beta_specs = _plotly_specs(at)
    assert beta_specs[1]["data"][0]["y"][-1] < 0
    assert beta_specs[1]["layout"]["yaxis"]["zeroline"] is True
    beta_md = "\n".join(el.value for el in at.markdown)
    assert "al menos 13 meses comparables" in beta_md
    assert "disponibles: 2" in beta_md


@pytest.mark.parametrize("case", ["missing", "invalid"])
def test_app_missing_or_invalid_analytics_config_warns_and_keeps_page_working(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)
    bad_path = tmp_path / "analytics.yml"
    if case == "invalid":
        bad_path.write_text("schema_version: 2\npercentiles: [\n", encoding="utf-8")
    monkeypatch.setattr(dashboard_data, "DEFAULT_ANALYTICS_PATH", bad_path)

    dataset = [
        _row(
            institution_code="bank_alpha",
            institution_label="Banco Alfa",
            period_end="2026-06-30",
            observation_id=1,
            metric_value="0.95",
        )
    ]
    _install_mock_http(monkeypatch, lambda req: _json_response(req, dataset))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert len(at.warning) == 1
    assert "alertas del mes" in at.warning[0].value
    assert "ranking comparable" in at.warning[0].value
    assert "percentil histórico" in at.warning[0].value
    assert "monto mínimo" in at.warning[0].value
    assert "no se aplicó" in at.warning[0].value
    assert "Alertas del mes" not in [el.value for el in at.subheader]
    assert "Ranking de bancos cubiertos" not in [el.value for el in at.subheader]
    assert ("Mes", "junio 2026") in [(m.label, m.value) for m in at.metric]
    assert len(at.dataframe) >= 1


def test_app_comparable_bank_ranking_table_ties_coverage_and_rounding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)

    dataset = [
        _row(
            institution_code="bank_alpha",
            institution_label="Banco Alfa",
            period_end="2026-06-30",
            observation_id=1,
            metric_value="0.950000000000000000",
        ),
        _row(
            institution_code="bank_gamma",
            institution_label="Banco Gamma",
            period_end="2026-06-30",
            observation_id=3,
            metric_value="0.800000000000000000",
        ),
        _row(
            institution_code="bank_beta",
            institution_label="Banco Beta",
            period_end="2026-06-30",
            observation_id=2,
            metric_value="0.800000000000000000",
        ),
        _row(
            institution_code="bank_delta",
            institution_label="Banco Delta",
            period_end="2026-06-30",
            observation_id=4,
            metric_value="0.700040000000000000",
        ),
        _row(
            institution_code="bank_epsilon",
            institution_label="Banco Épsilon",
            period_end="2026-06-30",
            observation_id=5,
            metric_value="0.700030000000000000",
        ),
        _row(
            institution_code="bank_zeta",
            institution_label="Banco Zeta",
            period_end="2026-06-30",
            observation_id=6,
            metric_value="0.990000000000000000",
            comparability="PROXY",
        ),
        _row(
            institution_code="bank_eta",
            institution_label="Banco Eta",
            period_end="2026-05-31",
            observation_id=7,
            metric_value="0.650000000000000000",
        ),
    ]
    _install_mock_http(monkeypatch, lambda req: _json_response(req, dataset))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert "Ranking de bancos cubiertos" in [el.value for el in at.subheader]

    ranking_df = at.dataframe[0].value
    assert list(ranking_df.columns) == ["Posición", "Banco", "Valor"]
    assert list(ranking_df["Posición"]) == [1, 2, 2, 4, 5]
    assert list(ranking_df["Banco"]) == [
        "Banco Alfa",
        "Banco Beta",
        "Banco Gamma",
        "Banco Delta",
        "Banco Épsilon",
    ]
    assert list(ranking_df["Valor"]) == ["95.00%", "80.00%", "80.00%", "70.00%", "70.00%"]

    page_md = "\n".join(el.value for el in at.markdown)
    assert "Cobertura del ranking: 5 de 7 bancos cubiertos con dato comparable." in page_md
    assert "no son empate" in page_md
    assert (
        "Bancos excluidos del ranking por comparabilidad no permitida: Banco Zeta (aproximada)."
        in page_md
    )
    assert (
        "Bancos cubiertos excluidos del ranking por falta de dato publicado en este mes: "
        "Banco Eta."
        in page_md
    )
    assert "solo a los bancos incluidos en el monitor y no al sistema completo" in page_md
    assert "un valor mayor y no que un banco sea mejor" in page_md

    definition = load_analytics_document(DEFAULT_ANALYTICS_PATH).rankings[0]
    expected_hash = analytics_definition_hash(definition)[:12]
    ranking_exp = _expander(at, "Definición del ranking")
    ranking_exp_md = "\n".join(el.value for el in ranking_exp.markdown)
    assert f"comparable_bank_ranking v1 (hash `{expected_hash}`)" in ranking_exp_md


@pytest.mark.parametrize(
    ("case", "extra_kwargs", "expected_text"),
    [
        (
            "mixed_scope",
            {
                "reporting_scope_code": "bank_with_sofom_er",
                "reporting_scope_label": "Bank with SOFOM ER",
            },
            "alcances de reporte distintos",
        ),
        (
            "mixed_definition_version",
            {"metric_definition_version": 2},
            "versiones distintas de definición",
        ),
    ],
)
def test_app_ranking_blocks_mixed_scope_and_mixed_version(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    extra_kwargs: dict[str, Any],
    expected_text: str,
) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)

    dataset = [
        _row(
            institution_code="bank_alpha",
            institution_label="Banco Alfa",
            period_end="2026-06-30",
            observation_id=1,
            metric_value="0.950000000000000000",
        ),
        _row(
            institution_code="bank_beta",
            institution_label="Banco Beta",
            period_end="2026-06-30",
            observation_id=2,
            metric_value="0.800000000000000000",
            **extra_kwargs,
        ),
    ]
    _install_mock_http(monkeypatch, lambda req: _json_response(req, dataset))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception, case
    assert "Ranking de bancos cubiertos" in [el.value for el in at.subheader]
    assert expected_text in "\n".join(el.value for el in at.markdown)
    # Only the lineage inputs table and the month table exist; no ranking table is drawn.
    assert all("Posición" not in list(df.value.columns) for df in at.dataframe)


def test_app_alerts_across_all_metrics_with_driver_and_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)

    # Selected indicator will be loans_to_deposits (calm), while loans_market_share triggers
    # largest_monthly_change (with driver) and missing_value.
    dataset: list[dict[str, Any]] = [
        _row(
            metric_code="loans_to_deposits",
            metric_label="Loans to deposits",
            institution_code="bbva_mexico",
            institution_label="BBVA México",
            period_end="2026-06-30",
            observation_id=1,
            metric_value="0.986299289879092689",
        ),
        _row(
            metric_code="loans_to_deposits",
            metric_label="Loans to deposits",
            institution_code="banorte",
            institution_label="Banorte",
            period_end="2026-06-30",
            observation_id=2,
            metric_value="0.986299289879092689",
        ),
    ]
    share_months = [
        "2025-05-31",
        "2025-06-30",
        "2025-07-31",
        "2025-08-31",
        "2025-09-30",
        "2025-10-31",
        "2025-11-30",
        "2025-12-31",
        "2026-01-31",
        "2026-02-28",
        "2026-03-31",
        "2026-04-30",
        "2026-05-31",
        "2026-06-30",
    ]
    for idx, month in enumerate(share_months):
        is_last = idx == len(share_months) - 1
        num_val = "1383" if is_last else str(988 + idx)
        den_val = "12500" if is_last else "10000"
        metric_val = "0.110640000000000000" if is_last else f"0.0{988 + idx}"
        if idx == len(share_months) - 2:
            num_val = "1000"
            metric_val = "0.100000000000000000"
        share_row = _row(
            metric_code="loans_market_share",
            metric_label="Loan market share",
            institution_code="bbva_mexico",
            institution_label="BBVA México",
            period_end=month,
            observation_id=100 + idx,
            metric_value=metric_val,
        )
        share_row["inputs"][0]["role"] = "denominator"
        share_row["inputs"][0]["concept_code"] = "gross_loans"
        share_row["inputs"][0]["institution_code"] = "banca_multiple_total"
        share_row["inputs"][0]["period_end"] = month
        share_row["inputs"][0]["value"] = den_val
        share_row["inputs"][1]["role"] = "numerator"
        share_row["inputs"][1]["concept_code"] = "gross_loans"
        share_row["inputs"][1]["institution_code"] = "bbva_mexico"
        share_row["inputs"][1]["period_end"] = month
        share_row["inputs"][1]["value"] = num_val
        dataset.append(share_row)

    dataset.append(
        _row(
            metric_code="loans_market_share",
            metric_label="Loan market share",
            institution_code="banorte",
            institution_label="Banorte",
            period_end="2026-05-31",
            observation_id=200,
            metric_value="0.120000000000000000",
        )
    )

    _install_mock_http(monkeypatch, lambda req: _json_response(req, dataset))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    # Switch to "Créditos / depósitos" (calm), yet alerts from loans_market_share still show.
    at.selectbox[0].select("Créditos / depósitos").run()
    assert not at.exception
    assert at.selectbox[0].value == "Créditos / depósitos"
    assert "Alertas del mes" in [el.value for el in at.subheader]

    page_md = "\n".join(el.value for el in at.markdown)
    assert (
        "BBVA México: la participación en cartera subió 1.06 puntos porcentuales, "
        "su mayor cambio mensual entre 13 comparables (ventana de 36 meses)."
        in page_md
    )
    assert (
        "En el mes el indicador subió 1.06 puntos porcentuales: la cartera del banco subió "
        "(efecto +3.45) y el total del sistema subió (efecto -2.38). "
        "Cifras redondeadas por separado."
        in page_md
    )
    assert (
        "Banorte: no tiene dato publicado de la participación en cartera en junio 2026, "
        "después de haber tenido dato en mayo 2026."
        in page_md
    )
    assert "Cobertura de alertas:" in page_md
    assert "Una alerta señala un dato inusual para revisar y no constituye una opinión" in page_md
    for forbidden in ("riesgo", "bueno", "malo", "recomienda", "recomendación"):
        assert forbidden not in page_md.lower()

    reasons_exp = _expander(at, "Revisiones no evaluadas")
    assert "Resumen por motivo" in "\n".join(el.value for el in reasons_exp.markdown)

    analytics_doc = load_analytics_document(DEFAULT_ANALYTICS_PATH)
    defs_exp = _expander(at, "Definiciones de alertas y descomposición")
    defs_md = "\n".join(el.value for el in defs_exp.markdown)
    for alert_def in analytics_doc.alerts:
        assert f"{alert_def.code} v{alert_def.definition_version}" in defs_md
        assert analytics_definition_hash(alert_def)[:12] in defs_md
    for driver_def in analytics_doc.drivers:
        assert f"{driver_def.code} v{driver_def.definition_version}" in defs_md
        assert analytics_definition_hash(driver_def)[:12] in defs_md


def test_app_no_alerts_state_shows_evaluated_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)

    dataset = [
        _row(
            institution_code="bank_alpha",
            institution_label="Banco Alfa",
            period_end="2026-06-30",
            observation_id=1,
            metric_value="0.986299289879092689",
        ),
        _row(
            institution_code="bank_beta",
            institution_label="Banco Beta",
            period_end="2026-06-30",
            observation_id=2,
            metric_value="0.800000000000000000",
        ),
    ]
    _install_mock_http(monkeypatch, lambda req: _json_response(req, dataset))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert "Alertas del mes" in [el.value for el in at.subheader]
    page_md = "\n".join(el.value for el in at.markdown)
    assert "Sin alertas este mes (2 revisiones evaluadas)." in page_md
    assert "Cobertura de alertas: 2 revisiones evaluadas" in page_md
    assert "Una alerta señala un dato inusual para revisar" in page_md


def test_app_ranking_counts_a_bank_known_only_by_another_metric(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)
    dataset = [
        _row(
            metric_code=metric_code,
            institution_code=code,
            institution_label=label,
            period_end="2026-06-30",
            observation_id=number,
            metric_value="0.500000000000000000",
        )
        for number, (metric_code, code, label) in enumerate(
            (
                ("loans_market_share", "bank_alpha", "Banco Alfa"),
                ("loans_market_share", "bank_beta", "Banco Beta"),
                ("loans_to_deposits", "bank_alpha", "Banco Alfa"),
                ("loans_to_deposits", "bank_beta", "Banco Beta"),
                ("loans_to_deposits", "bank_star", "Banco *Estrella*"),
            ),
            start=1,
        )
    ]
    _install_mock_http(monkeypatch, lambda req: _json_response(req, dataset))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    at.selectbox[0].select("Participación en cartera de crédito").run()

    assert not at.exception
    page = "\n".join(el.value for el in at.markdown)
    assert "Cobertura del ranking: 2 de 3 bancos cubiertos con dato comparable." in page
    assert "por falta de dato publicado en este mes: Banco \\*Estrella\\*." in page
    assert [el.value for el in at.metric][1] == "2 de 3"
    assert any("de cualquier indicador" in el.value for el in at.caption)


def test_app_hidden_low_amount_bank_hides_ratio_and_shows_notice_and_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)

    def deposits_row(
        *,
        institution_code: str,
        institution_label: str,
        period_end: str,
        observation_id: int,
        metric_value: str,
        denominator: str,
        numerator: str,
    ) -> dict[str, Any]:
        row = _row(
            institution_code=institution_code,
            institution_label=institution_label,
            period_end=period_end,
            observation_id=observation_id,
            metric_value=metric_value,
        )
        row["inputs"][0]["value"] = denominator
        row["inputs"][1]["value"] = numerator
        return row

    dataset = [
        deposits_row(
            institution_code="bank_alfa",
            institution_label="Banco Alfa",
            period_end="2026-06-30",
            observation_id=1,
            metric_value="0.950000000000000000",
            denominator="1000000000",
            numerator="950000000",
        ),
        deposits_row(
            institution_code="bank_bajo",
            institution_label="Banco Bajo",
            period_end="2026-04-30",
            observation_id=2,
            metric_value="0.500000000000000000",
            denominator="1000000000",
            numerator="500000000",
        ),
        deposits_row(
            institution_code="bank_bajo",
            institution_label="Banco Bajo",
            period_end="2026-05-31",
            observation_id=3,
            metric_value="0.600000000000000000",
            denominator="1000000000",
            numerator="600000000",
        ),
        deposits_row(
            institution_code="bank_bajo",
            institution_label="Banco Bajo",
            period_end="2026-06-30",
            observation_id=4,
            metric_value="0.888812345678900000",
            denominator="100000000.00",
            numerator="88881234.56",
        ),
        deposits_row(
            institution_code="bank_oculto",
            institution_label="Banco Oculto",
            period_end="2026-06-30",
            observation_id=5,
            metric_value="0.777700000000000000",
            denominator="50000000.00",
            numerator="38885000.00",
        ),
        deposits_row(
            institution_code="bank_gamma",
            institution_label="Banco Gamma",
            period_end="2026-05-31",
            observation_id=6,
            metric_value="0.650000000000000000",
            denominator="1000000000",
            numerator="650000000",
        ),
    ]
    _install_mock_http(monkeypatch, lambda req: _json_response(req, dataset))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert at.selectbox[1].options == [
        "Banco Alfa",
        "Banco Bajo",
        "Banco Gamma",
        "Banco Oculto",
    ]
    assert [(m.label, m.value) for m in at.metric] == [
        ("Mes", "junio 2026"),
        ("Bancos con dato publicado", "3 de 4"),
        ("Alcance", "Banco individual"),
    ]

    page_md = "\n".join(el.value for el in at.markdown)
    assert (
        "No se muestra el indicador de un banco cuando el monto entre el que se divide es "
        "menor a 250 millones de pesos."
    ) in page_md
    assert "Monto muy bajo para calcular: Banco Bajo, Banco Oculto." in page_md
    assert "Sin dato publicado para este mes: Banco Gamma." in page_md
    missing_ranking = next(
        el.value for el in at.markdown if "Bancos cubiertos excluidos del ranking" in el.value
    )
    assert "Banco Gamma." in missing_ranking
    assert "Banco Bajo" not in missing_ranking
    assert "Banco Oculto" not in missing_ranking
    assert "1 de 4 bancos cubiertos con dato comparable" in page_md

    page_text = _collect_page_text(at)
    assert "88.88%" not in page_text
    assert "0.888812345678900000" not in page_text
    assert "77.77%" not in page_text
    assert "0.777700000000000000" not in page_text
    assert "Banco Bajo: no tiene dato publicado" not in page_text
    assert "Banco Oculto: no tiene dato publicado" not in page_text

    month_df = next(
        table.value for table in at.dataframe if "Valor exacto" in table.value.columns
    )
    for label in ("Banco Bajo", "Banco Oculto"):
        hidden_row = month_df[month_df["Banco"] == label].iloc[0]
        assert hidden_row["Valor"] == LOW_AMOUNT_TEXT_ES
        assert hidden_row["Valor exacto"] == ""
    alfa_row = month_df[month_df["Banco"] == "Banco Alfa"].iloc[0]
    assert alfa_row["Valor"] == "95.00%"

    # Hidden bank detail: notice, gap in the line chart, and inputs in the expander.
    at.selectbox[1].select("Banco Bajo").run()
    assert not at.exception
    assert "monto muy bajo para calcular" in "\n".join(
        el.value for el in at.markdown
    ).lower()
    assert "**Banco Bajo** (junio 2026): monto muy bajo para calcular." in [
        el.value for el in at.markdown
    ]
    line_trace = _plotly_specs(at)[1]["data"][0]
    assert line_trace["x"] == ["abril 2026", "mayo 2026", "junio 2026"]
    assert line_trace["y"][:2] == [50.0, 60.0]
    assert line_trace["y"][2] is None
    lineage = _expander(at, "De dónde sale este dato")
    inputs_df = lineage.dataframe[0].value
    assert list(inputs_df["Valor"]) == [
        "100,000,000.00 MXN",
        "88,881,234.56 MXN",
    ]
    assert "monto muy bajo para calcular" in "\n".join(
        el.value for el in lineage.markdown
    ).lower()
    assert "88.88%" not in _collect_page_text(at)
    assert "Meses sin dato dentro de la ventana histórica: junio 2026" not in "\n".join(
        el.value for el in at.markdown
    )

    # A bank whose rows are all hidden is still offered and keeps its inputs visible.
    at.selectbox[1].select("Banco Oculto").run()
    assert not at.exception
    assert "**Banco Oculto** (junio 2026): monto muy bajo para calcular." in [
        el.value for el in at.markdown
    ]
    occult_inputs = _expander(at, "De dónde sale este dato").dataframe[0].value
    assert list(occult_inputs["Valor"]) == [
        "50,000,000.00 MXN",
        "38,885,000.00 MXN",
    ]
    assert "77.77%" not in _collect_page_text(at)
    _assert_no_secrets(at)


def test_app_opens_on_the_same_indicator_when_a_new_one_sorts_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)
    dataset: list[dict[str, Any]] = []
    for number, code in enumerate(("delinquency_ratio", "deposits_market_share"), start=1):
        row = _row(
            metric_code=code,
            institution_code="bank_alpha",
            institution_label="Banco Alfa",
            period_end="2026-06-30",
            observation_id=number,
            metric_value="0.05",
        )
        if code == "delinquency_ratio":
            row["inputs"][0]["role"] = "stage_3"
            row["inputs"][0]["concept_code"] = "loans_stage_3"
            row["inputs"][1]["role"] = "stages_1_2"
            row["inputs"][1]["concept_code"] = "loans_stages_1_2"
        dataset.append(row)
    _install_mock_http(monkeypatch, lambda req: _json_response(req, dataset))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert at.selectbox[0].options[0] == "Índice de morosidad (IMOR)"
    assert at.selectbox[0].value == "Participación en captación tradicional"


def test_app_shows_no_value_when_the_minimum_amount_cannot_be_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MBM_SUPABASE_URL", BASE_URL)
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)
    row = _row(
        institution_code="bank_alfa",
        institution_label="Banco Alfa",
        period_end="2026-06-30",
        observation_id=1,
        metric_value="0.950000000000000000",
    )
    row["inputs"][0]["unit_code"] = "USD"
    _install_mock_http(monkeypatch, lambda req: _json_response(req, [row]))

    at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    assert not at.exception
    assert [item.value for item in at.error] == [
        "No fue posible revisar los montos mínimos de los indicadores. "
        "Intenta de nuevo más tarde."
    ]
    assert "95.00%" not in _collect_page_text(at)
