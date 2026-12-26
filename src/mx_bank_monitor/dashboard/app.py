"""Public Spanish dashboard reading public.regulatory_bank_metrics_v1."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

import httpx
import pandas as pd
import plotly.graph_objects as go  # type: ignore[import-untyped]
import streamlit as st

from mx_bank_monitor.dashboard.data import (
    REQUEST_TIMEOUT_SECONDS,
    DashboardDataError,
    PublishedMetric,
    SeriesPoint,
    available_months,
    build_month_csv,
    display_accepted_by_label,
    display_comparability_label,
    display_concept_label,
    display_metric_label,
    display_scope_label,
    format_exact_amount,
    format_metric_value,
    format_mexico_city_time,
    format_month_es,
    format_source_locator,
    institution_series,
    institutions_for_metric,
    load_published_metrics,
    metric_codes,
    missing_institutions_for_month,
    rows_for_metric,
    rows_for_month,
)
from mx_bank_monitor.settings import get_settings

_PRIMARY_COLOR = "#2a78d6"
_GRID_COLOR = "rgba(128,128,128,0.25)"  # Faint on the light and the dark theme.
_CACHE_TTL_SECONDS = 600


@st.cache_data(ttl=_CACHE_TTL_SECONDS)
def _load_metrics_cached(base_url: str, publishable_key: str) -> tuple[PublishedMetric, ...]:
    with httpx.Client(follow_redirects=False, timeout=REQUEST_TIMEOUT_SECONDS) as client:
        return load_published_metrics(client, base_url, publishable_key)


def _plotly_value(row: PublishedMetric) -> float:
    # Floats are used only when handing coordinates to Plotly.
    scaled = (
        row.metric_value * Decimal("100")
        if row.display_format == "percent"
        else row.metric_value
    )
    return float(scaled)


def _build_bar_chart(rows: Sequence[PublishedMetric]) -> go.Figure:
    ordered = list(reversed(rows))
    labels = [format_metric_value(row) for row in ordered]
    fig = go.Figure(
        data=[
            go.Bar(
                orientation="h",
                x=[_plotly_value(row) for row in ordered],
                y=[row.institution_label for row in ordered],
                text=labels,
                textposition="outside",
                cliponaxis=False,
                width=0.55,
                marker={"color": _PRIMARY_COLOR, "cornerradius": 4},
                customdata=labels,
                hovertemplate="%{y}: %{customdata}<extra></extra>",
            )
        ]
    )
    fig.update_layout(
        showlegend=False,
        height=42 * len(ordered) + 60,
        margin={"l": 10, "r": 70, "t": 20, "b": 20},
        plot_bgcolor="rgba(0,0,0,0)",
        paper_bgcolor="rgba(0,0,0,0)",
        # Every bar carries its value, so the axis would only repeat it.
        xaxis={"visible": False},
        yaxis={"title": None, "showgrid": False},
    )
    return fig


def _build_line_chart(series: Sequence[SeriesPoint]) -> go.Figure:
    x_labels = [format_month_es(point.period_end) for point in series]
    y_values: list[float | None] = [
        _plotly_value(point.metric) if point.metric is not None else None for point in series
    ]
    hover_values = [
        (
            f"{format_metric_value(point.metric)} (aproximado)"
            if point.metric.comparability == "PROXY"
            else format_metric_value(point.metric)
        )
        if point.metric is not None
        else "Sin dato publicado"
        for point in series
    ]
    is_percent = any(
        point.metric is not None and point.metric.display_format == "percent" for point in series
    )
    fig = go.Figure(
        data=[
            go.Scatter(
                x=x_labels,
                y=y_values,
                mode="lines+markers",
                connectgaps=False,
                line={"color": _PRIMARY_COLOR, "width": 2},
                marker={"color": _PRIMARY_COLOR, "size": 8},
                customdata=hover_values,
                hovertemplate="%{x}: %{customdata}<extra></extra>",
            )
        ]
    )
    fig.update_layout(
        showlegend=False,
        height=300,
        margin={"l": 10, "r": 20, "t": 20, "b": 20},
        plot_bgcolor="rgba(0,0,0,0)",
        paper_bgcolor="rgba(0,0,0,0)",
        xaxis={
            "title": None,
            "type": "category",
            "categoryorder": "array",
            "categoryarray": x_labels,
            "showgrid": False,
        },
        yaxis={
            "title": None,
            "showgrid": True,
            "gridcolor": _GRID_COLOR,
            "ticksuffix": "%" if is_percent else "",
        },
    )
    return fig


def _unique_label_map(items: Sequence[tuple[str, str]]) -> dict[str, str]:
    counts: dict[str, int] = {}
    for _, label in items:
        counts[label] = counts.get(label, 0) + 1
    return {
        f"{label} ({code})" if counts[label] > 1 else label: code
        for code, label in items
    }


def _select_controls(
    metrics: Sequence[PublishedMetric],
) -> tuple[str, tuple[PublishedMetric, ...], date]:
    codes = metric_codes(metrics)
    fallback_by_code = {row.metric_code: row.metric_label for row in metrics}
    if len(codes) > 1:
        code_by_label = _unique_label_map(
            [(code, display_metric_label(code, fallback_by_code[code])) for code in codes]
        )
        col_metric, col_month = st.columns(2)
        selected_metric_label = col_metric.selectbox("Indicador", options=tuple(code_by_label))
        selected_code = code_by_label[selected_metric_label]
        metric_rows = rows_for_metric(metrics, selected_code)
        month_by_label = {
            format_month_es(month): month for month in available_months(metric_rows)
        }
        selected_month_label = col_month.selectbox("Mes", options=tuple(month_by_label))
        return selected_code, metric_rows, month_by_label[selected_month_label]

    selected_code = codes[0]
    metric_rows = rows_for_metric(metrics, selected_code)
    month_by_label = {format_month_es(month): month for month in available_months(metric_rows)}
    col_month, _ = st.columns([1, 2])
    selected_month_label = col_month.selectbox("Mes", options=tuple(month_by_label))
    return selected_code, metric_rows, month_by_label[selected_month_label]


def _render_summary_tiles(
    month_rows: Sequence[PublishedMetric],
    total_banks: int,
    selected_month: date,
) -> None:
    scopes = sorted(
        {
            display_scope_label(row.reporting_scope_code, row.reporting_scope_label)
            for row in month_rows
        }
    )
    scope_text = ", ".join(scopes) if scopes else "Sin dato"
    col_month, col_banks, col_scope = st.columns(3)
    col_month.metric("Mes", format_month_es(selected_month))
    col_banks.metric("Bancos con dato publicado", f"{len(month_rows)} de {total_banks}")
    col_scope.metric("Alcance", scope_text)


def _render_month_chart(
    month_rows: Sequence[PublishedMetric],
    missing_labels: Sequence[str],
) -> None:
    chart_rows = tuple(row for row in month_rows if row.comparability != "PROXY")
    proxy_rows = tuple(row for row in month_rows if row.comparability == "PROXY")

    if chart_rows:
        st.plotly_chart(_build_bar_chart(chart_rows))
    else:
        st.info("No hay valores comparables para graficar en este mes.")

    if proxy_rows:
        lines = "\n".join(
            f"- {row.institution_label}: {format_metric_value(row)} (aproximado)"
            for row in proxy_rows
        )
        st.markdown(f"Valores excluidos de la gráfica por comparabilidad aproximada:\n{lines}")

    if missing_labels:
        st.markdown(f"Sin dato publicado para este mes: {', '.join(missing_labels)}.")


def _render_lineage_expander(
    selected_row: PublishedMetric | None,
    bank_label: str,
    selected_month: date,
) -> None:
    with st.expander("De dónde sale este dato"):
        if selected_row is None:
            st.info(
                f"Sin dato publicado para {bank_label} en {format_month_es(selected_month)}."
            )
            return

        scope_label = display_scope_label(
            selected_row.reporting_scope_code,
            selected_row.reporting_scope_label,
        )
        comparability_label = display_comparability_label(selected_row.comparability)
        st.markdown(
            f"- **Alcance:** {scope_label}\n"
            f"- **Comparabilidad:** {comparability_label}\n"
            f"- **Versión de definición:** {selected_row.metric_definition_version}\n"
            f"- **Metodología:** {selected_row.methodology_description}\n"
            f"- **Calculado:** {format_mexico_city_time(selected_row.calculated_at)}\n"
            f"- **Publicado:** {format_mexico_city_time(selected_row.published_at)}"
        )

        inputs_df = pd.DataFrame(
            {
                "Concepto": [
                    display_concept_label(item.concept_code) for item in selected_row.inputs
                ],
                "Valor": [
                    format_exact_amount(item.value, item.unit_code) for item in selected_row.inputs
                ],
                "Aceptado por": [
                    display_accepted_by_label(item.accepted_by) for item in selected_row.inputs
                ],
                "Archivo fuente": [item.source_url for item in selected_row.inputs],
                "SHA-256": [item.source_sha256 for item in selected_row.inputs],
                "Posición en el archivo": [
                    format_source_locator(item.source_locator) for item in selected_row.inputs
                ],
            }
        )
        st.dataframe(
            inputs_df,
            hide_index=True,
            column_config={"Archivo fuente": st.column_config.LinkColumn("Archivo fuente")},
        )


def _render_bank_section(
    metric_rows: Sequence[PublishedMetric],
    month_rows: Sequence[PublishedMetric],
    selected_month: date,
) -> None:
    st.subheader("Detalle por banco")
    banks = institutions_for_metric(metric_rows)
    code_by_label = _unique_label_map(
        [(bank.institution_code, bank.institution_label) for bank in banks]
    )
    selected_bank_label = st.selectbox("Banco", options=tuple(code_by_label))
    selected_bank_code = code_by_label[selected_bank_label]

    series = institution_series(metric_rows, selected_bank_code)
    published_metrics = [
        (point.period_end, point.metric) for point in series if point.metric is not None
    ]
    if len(published_metrics) == 1:
        only_month, only_metric = published_metrics[0]
        suffix = " (aproximado)" if only_metric.comparability == "PROXY" else ""
        st.markdown(
            f"**{selected_bank_label}** ({format_month_es(only_month)}): "
            f"{format_metric_value(only_metric)}{suffix}"
        )
    elif len(published_metrics) > 1:
        st.plotly_chart(_build_line_chart(series))

    selected_row = next(
        (row for row in month_rows if row.institution_code == selected_bank_code),
        None,
    )
    _render_lineage_expander(selected_row, selected_bank_label, selected_month)


def _render_month_table(
    month_rows: Sequence[PublishedMetric],
    metric_code: str,
    selected_month: date,
) -> None:
    st.subheader("Tabla del mes")
    month_df = pd.DataFrame(
        {
            "Banco": [row.institution_label for row in month_rows],
            "Valor": [format_metric_value(row) for row in month_rows],
            "Valor exacto": [format(row.metric_value, "f") for row in month_rows],
            "Unidad": [row.output_unit_code for row in month_rows],
            "Alcance": [
                display_scope_label(row.reporting_scope_code, row.reporting_scope_label)
                for row in month_rows
            ],
            "Comparabilidad": [
                display_comparability_label(row.comparability) for row in month_rows
            ],
            "Versión": [row.metric_definition_version for row in month_rows],
        }
    )
    st.dataframe(month_df, hide_index=True)
    st.download_button(
        label="Descargar CSV del mes",
        data=build_month_csv(month_rows),
        file_name=f"{metric_code}_{selected_month.isoformat()}.csv",
        mime="text/csv",
    )


def main() -> None:
    st.set_page_config(page_title="Monitor Bancario", layout="wide")
    st.title("Monitor Bancario")
    st.caption(
        "Indicadores calculados con datos públicos de la CNBV. "
        "No es una publicación oficial de la CNBV."
    )

    settings = get_settings()
    supabase_url = (settings.supabase_url or "").strip()
    publishable_key = (settings.supabase_publishable_key or "").strip()
    if not supabase_url or not publishable_key:
        st.info(
            "El tablero aún no está configurado. Configura la URL pública y la llave "
            "publicable de Supabase para consultar los indicadores."
        )
        return

    try:
        metrics = _load_metrics_cached(supabase_url, publishable_key)
    except DashboardDataError:
        st.error(
            "No fue posible cargar los indicadores publicados en este momento. "
            "Intenta de nuevo más tarde."
        )
        return

    if not metrics:
        st.info("Todavía no hay datos publicados disponibles.")
        return

    selected_code, metric_rows, selected_month = _select_controls(metrics)
    metric_name = display_metric_label(selected_code, metric_rows[0].metric_label)
    st.subheader(metric_name)

    month_rows = rows_for_month(metric_rows, selected_month)
    missing_banks = missing_institutions_for_month(metric_rows, selected_month)
    total_banks = len(month_rows) + len(missing_banks)

    _render_summary_tiles(month_rows, total_banks, selected_month)
    _render_month_chart(month_rows, [bank.institution_label for bank in missing_banks])
    _render_bank_section(metric_rows, month_rows, selected_month)
    _render_month_table(month_rows, selected_code, selected_month)


if __name__ == "__main__":
    main()
