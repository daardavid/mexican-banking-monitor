"""Public Spanish dashboard reading public.regulatory_bank_metrics_v1."""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pandas as pd
import plotly.graph_objects as go  # type: ignore[import-untyped]
import streamlit as st

from mx_bank_monitor.config.models import AnalyticsDocument, PercentileDefinition
from mx_bank_monitor.dashboard.data import (
    ALERTS_NEUTRALITY_NOTE_ES,
    DEFAULT_ANALYTICS_PATH,
    LOW_AMOUNT_TEXT_ES,
    RANKING_ROUNDED_DISPLAY_NOTE_ES,
    RANKING_SCOPE_NOTE_ES,
    REQUEST_TIMEOUT_SECONDS,
    DashboardDataError,
    InstitutionSummary,
    LoadedAnalyticsConfig,
    MetricDetailExpectation,
    MetricInputAmount,
    PublishedDataChangedError,
    PublishedMetric,
    PublishedMetricRows,
    SeriesPoint,
    active_alert_definitions,
    alert_ratio_driver,
    available_months,
    bank_historical_percentile,
    build_month_csv,
    display_accepted_by_label,
    display_comparability_label,
    display_concept_label,
    display_institution_label,
    display_metric_label,
    display_scope_label,
    driver_spec_for_metric,
    format_alert_sentence_es,
    format_alerts_coverage_es,
    format_alerts_definitions_es,
    format_alerts_not_evaluated_es,
    format_driver_sentence_es,
    format_exact_amount,
    format_metric_value,
    format_mexico_city_time,
    format_minimum_amount_note_es,
    format_month_es,
    format_no_alerts_es,
    format_percentile_definition_es,
    format_percentile_missing_months_es,
    format_percentile_summary_es,
    format_ranking_coverage_es,
    format_ranking_definition_es,
    format_ranking_excluded_banks_es,
    format_ranking_missing_banks_es,
    format_source_locator,
    growth_nominal_note,
    institution_series,
    institutions_for_metric,
    load_analytics_config,
    load_published_metric_details,
    load_published_metric_light_inputs,
    load_published_metrics,
    market_share_coverage_sentence,
    metric_codes,
    minimum_amount_metric_codes,
    missing_institutions_for_month,
    month_alerts,
    month_bank_ranking,
    percentile_definition_for_metric,
    ranking_definition_for_metric,
    ranking_has_rounded_display_collision,
    rows_for_metric,
    rows_for_month,
    snapshot_metadata,
    split_low_amounts,
    with_light_inputs,
    with_unique_labels,
)
from mx_bank_monitor.dashboard.indicator_views import (
    render_bank_capital,
    render_cetes_inflation_udi,
    render_sofipos,
)
from mx_bank_monitor.dashboard.indicators import (
    BANK_CAPITAL_INDICATOR_CODES,
    BANXICO_INDICATOR_CODES,
    SOFIPO_INDICATOR_CODES,
    OfficialIndicator,
    load_official_indicators,
)
from mx_bank_monitor.domain.alerts import MissingValueFacts, TriggeredAlert
from mx_bank_monitor.domain.percentiles import HistoricalPercentileResult
from mx_bank_monitor.settings import get_settings

_PRIMARY_COLOR = "#2a78d6"
_GRID_COLOR = "rgba(128,128,128,0.25)"  # Faint on the light and the dark theme.
_CACHE_TTL_SECONDS = 600
_DATA_CHANGED_RETRY_KEY = "_dashboard_retry_after_data_change"
_LOAD_ERROR_TEXT = (
    "No fue posible cargar los indicadores publicados en este momento. "
    "Intenta de nuevo más tarde."
)
_MINIMUM_ERROR_TEXT = (
    "No fue posible revisar los montos mínimos de los indicadores. "
    "Intenta de nuevo más tarde."
)
_LOGGER = logging.getLogger("mx_bank_monitor.dashboard")
_VIEW_BANK_METRICS = "Indicadores de bancos"
_VIEW_BANK_CAPITAL = "Capital de los bancos"
_VIEW_SOFIPOS = "SOFIPOs"
_VIEW_BANXICO = "CETES, inflación y UDI"
_VIEW_OPTIONS = (
    _VIEW_BANK_METRICS,
    _VIEW_BANK_CAPITAL,
    _VIEW_SOFIPOS,
    _VIEW_BANXICO,
)
_INDICATOR_CODES_BY_VIEW: dict[str, tuple[str, ...]] = {
    _VIEW_BANK_CAPITAL: BANK_CAPITAL_INDICATOR_CODES,
    _VIEW_SOFIPOS: SOFIPO_INDICATOR_CODES,
    _VIEW_BANXICO: BANXICO_INDICATOR_CODES,
}


@st.cache_resource(ttl=_CACHE_TTL_SECONDS)
def _load_metrics_cached(
    base_url: str, publishable_key: str
) -> tuple[tuple[PublishedMetric, ...], datetime]:
    with httpx.Client(follow_redirects=False, timeout=REQUEST_TIMEOUT_SECONDS) as client:
        read_at = datetime.now(UTC)
        return load_published_metrics(client, base_url, publishable_key), read_at


type _MetricDetailCacheKey = tuple[str, str, str, str, str, int]
type _LightInputRow = tuple[tuple[str, str, date], tuple[MetricInputAmount, ...]]


@st.cache_data(ttl=_CACHE_TTL_SECONDS)
def _load_light_inputs_cached(
    base_url: str,
    publishable_key: str,
    metric_code: str,
    expected_count: int,
    expected_newest_published_at_text: str | None,
) -> tuple[_LightInputRow, ...]:
    expected_newest = (
        datetime.fromisoformat(expected_newest_published_at_text)
        if expected_newest_published_at_text is not None
        else None
    )
    with httpx.Client(follow_redirects=False, timeout=REQUEST_TIMEOUT_SECONDS) as client:
        return load_published_metric_light_inputs(
            client,
            base_url,
            publishable_key,
            metric_code=metric_code,
            expected_count=expected_count,
            expected_newest_published_at=expected_newest,
        )


def _attach_light_inputs(
    base_url: str,
    publishable_key: str,
    metrics: Sequence[PublishedMetric],
    metric_codes: Sequence[str],
) -> PublishedMetricRows:
    merged = (
        metrics if isinstance(metrics, PublishedMetricRows) else PublishedMetricRows(metrics)
    )
    expected_count, expected_newest = snapshot_metadata(metrics)
    newest_text = expected_newest.isoformat() if expected_newest is not None else None
    for metric_code in metric_codes:
        if not rows_for_metric(merged, metric_code):
            continue
        light_inputs = _load_light_inputs_cached(
            base_url,
            publishable_key,
            metric_code,
            expected_count,
            newest_text,
        )
        merged = with_light_inputs(merged, metric_code, light_inputs)
    return merged


def _split_for_loaded_codes(
    metrics: Sequence[PublishedMetric],
    document: AnalyticsDocument,
    loaded_codes: Sequence[str],
) -> tuple[PublishedMetricRows, PublishedMetricRows]:
    loaded_set = set(loaded_codes)
    loaded_rows = [row for row in metrics if row.metric_code in loaded_set]
    hidden_keys: set[tuple[str, str, date]] = set()
    if loaded_rows:
        _, hidden = split_low_amounts(loaded_rows, document)
        hidden_keys.update(
            (row.metric_code, row.institution_code, row.period_end) for row in hidden
        )
    visible: list[PublishedMetric] = []
    hidden_rows: list[PublishedMetric] = []
    for row in metrics:
        key = (row.metric_code, row.institution_code, row.period_end)
        if key in hidden_keys:
            hidden_rows.append(row)
        else:
            visible.append(row)
    metadata = metrics._metadata if isinstance(metrics, PublishedMetricRows) else None
    return (
        PublishedMetricRows(visible, metadata=metadata),
        PublishedMetricRows(hidden_rows, metadata=metadata),
    )


def _detail_cache_key(row: PublishedMetric) -> _MetricDetailCacheKey:
    return (
        row.metric_code,
        row.institution_code,
        row.period_end.isoformat(),
        format(row.metric_value, "f"),
        row.published_at.isoformat(),
        row.metric_definition_version,
    )


@st.cache_data(ttl=_CACHE_TTL_SECONDS)
def _load_metric_details_cached(
    base_url: str,
    publishable_key: str,
    expectations: tuple[_MetricDetailCacheKey, ...],
) -> tuple[PublishedMetric, ...]:
    parsed = tuple(
        MetricDetailExpectation(
            metric_code=metric_code,
            institution_code=institution_code,
            period_end=date.fromisoformat(period_end_text),
            metric_value=Decimal(metric_value_text),
            published_at=datetime.fromisoformat(published_at_text),
            metric_definition_version=definition_version,
        )
        for (
            metric_code,
            institution_code,
            period_end_text,
            metric_value_text,
            published_at_text,
            definition_version,
        ) in expectations
    )
    with httpx.Client(follow_redirects=False, timeout=REQUEST_TIMEOUT_SECONDS) as client:
        return load_published_metric_details(
            client,
            base_url,
            publishable_key,
            parsed,
        )


def _load_metric_details(
    base_url: str,
    publishable_key: str,
    rows: Sequence[PublishedMetric],
) -> dict[tuple[str, str, date], PublishedMetric]:
    expectations = tuple(sorted({_detail_cache_key(row) for row in rows}))
    if not expectations:
        return {}
    fetched = _load_metric_details_cached(base_url, publishable_key, expectations)
    return {
        (row.metric_code, row.institution_code, row.period_end): row for row in fetched
    }


def _retry_after_published_change(can_retry: bool) -> None:
    """Clear loaded data and restart once when a publication changed mid-load."""
    if not can_retry:
        return
    _load_metrics_cached.clear()
    _load_light_inputs_cached.clear()
    _load_metric_details_cached.clear()
    st.session_state[_DATA_CHANGED_RETRY_KEY] = True
    st.rerun()


@st.cache_data(ttl=_CACHE_TTL_SECONDS)
def _load_indicators_cached(
    base_url: str, publishable_key: str, indicator_codes: tuple[str, ...]
) -> tuple[tuple[OfficialIndicator, ...], datetime]:
    with httpx.Client(follow_redirects=False, timeout=REQUEST_TIMEOUT_SECONDS) as client:
        read_at = datetime.now(UTC)
        return (
            load_official_indicators(
                client,
                base_url,
                publishable_key,
                indicator_codes=indicator_codes,
            ),
            read_at,
        )


@st.cache_data
def _load_analytics_cached(path_text: str) -> LoadedAnalyticsConfig:
    return load_analytics_config(Path(path_text))


def _markdown_text(value: str) -> str:
    return re.sub(r"([\\`*_\[\]$<~:])", r"\\\1", value)


def _plotly_text(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;")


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
    values = [_plotly_value(row) for row in ordered]
    has_negative = min(values) < 0
    # A label outside a negative bar needs room between the bar and the bank name.
    padding = 0.2 * (max(*values, 0.0) - min(values))
    fig = go.Figure(
        data=[
            go.Bar(
                orientation="h",
                x=values,
                y=[_plotly_text(row.institution_label) for row in ordered],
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
    xaxis_layout: dict[str, object] = (
        {
            "showticklabels": False,
            "showgrid": False,
            "zeroline": True,
            "zerolinecolor": _GRID_COLOR,
            "zerolinewidth": 1,
            "range": [min(values) - padding, max(*values, 0.0) + padding],
        }
        if has_negative
        else {"visible": False}
    )
    fig.update_layout(
        showlegend=False,
        height=42 * len(ordered) + 60,
        margin={"l": 10, "r": 70, "t": 20, "b": 20},
        plot_bgcolor="rgba(0,0,0,0)",
        paper_bgcolor="rgba(0,0,0,0)",
        # Every bar carries its value, so the axis would only repeat it.
        xaxis=xaxis_layout,
        yaxis={"title": None, "showgrid": False},
    )
    return fig


def _build_line_chart(
    series: Sequence[SeriesPoint],
    *,
    low_amount_periods: Collection[date] = (),
) -> go.Figure:
    """Draw comparable values only; PROXY and hidden low-amount months are gaps."""
    shown = [
        point.metric
        if point.metric is not None
        and point.metric.comparability != "PROXY"
        and point.period_end not in low_amount_periods
        else None
        for point in series
    ]
    x_labels = [format_month_es(point.period_end) for point in series]
    y_values: list[float | None] = [
        _plotly_value(metric) if metric is not None else None for metric in shown
    ]
    hover_values = [
        format_metric_value(metric) if metric is not None else None for metric in shown
    ]
    is_percent = any(
        metric is not None and metric.display_format == "percent" for metric in shown
    )
    has_negative = any(metric is not None and metric.metric_value < 0 for metric in shown)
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
            "zeroline": has_negative,
            "zerolinecolor": _GRID_COLOR,
            "zerolinewidth": 1,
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


_FIRST_METRIC = "deposits_market_share"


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
        # A new metric must not change the page that opens first.
        selected_metric_label = col_metric.selectbox(
            "Indicador",
            options=tuple(code_by_label),
            index=codes.index(_FIRST_METRIC) if _FIRST_METRIC in codes else 0,
        )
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
    st.caption(
        "El total cuenta los bancos con algún mes publicado de cualquier indicador. "
        "Un banco o un mes sin ningún valor publicado no aparece en esta página."
    )


def _render_month_chart(
    metric_code: str,
    month_rows: Sequence[PublishedMetric],
    missing_banks: Sequence[InstitutionSummary],
    low_amount_banks: Sequence[InstitutionSummary] = (),
) -> None:
    chart_rows = tuple(row for row in month_rows if row.comparability != "PROXY")
    proxy_rows = tuple(row for row in month_rows if row.comparability == "PROXY")

    if chart_rows:
        st.plotly_chart(_build_bar_chart(chart_rows))
    else:
        st.info("No hay valores comparables para graficar en este mes.")

    if low_amount_banks:
        names = _markdown_text(", ".join(bank.institution_label for bank in low_amount_banks))
        st.markdown(f"{LOW_AMOUNT_TEXT_ES.capitalize()}: {names}.")

    coverage = market_share_coverage_sentence(metric_code, month_rows, missing_banks)
    if coverage is not None:
        st.markdown(coverage)

    if proxy_rows:
        lines = "\n".join(
            f"- {_markdown_text(row.institution_label)}: {format_metric_value(row)} (aproximado)"
            for row in proxy_rows
        )
        st.markdown(f"Valores excluidos de la gráfica por comparabilidad aproximada:\n{lines}")

    if missing_banks:
        names = _markdown_text(", ".join(bank.institution_label for bank in missing_banks))
        st.markdown(f"Sin dato publicado para este mes: {names}.")


def _render_alerts_section(
    all_metrics: Sequence[PublishedMetric],
    visible_metrics: Sequence[PublishedMetric],
    hidden_metrics: Sequence[PublishedMetric],
    selected_month: date,
    analytics_config: LoadedAnalyticsConfig,
    base_url: str,
    publishable_key: str,
    can_retry_after_change: bool,
) -> dict[tuple[str, str, date], PublishedMetric]:
    document = analytics_config.document
    if document is None or not active_alert_definitions(document):
        return {}

    st.subheader("Alertas del mes")
    result = month_alerts(
        visible_metrics,
        selected_month,
        document,
        hidden=hidden_metrics,
    )
    covered_banks = institutions_for_metric(all_metrics)
    escaped_labels = {
        bank.institution_code: _markdown_text(bank.institution_label)
        for bank in covered_banks
    }
    metric_fallbacks = {
        code: rows_for_metric(all_metrics, code)[0].metric_label
        for code in metric_codes(all_metrics)
    }
    alert_row_indexes: dict[str, dict[tuple[str, date], PublishedMetric]] = {}
    visible_row_indexes: dict[str, dict[tuple[str, date], PublishedMetric]] = {}

    def indexed_row(
        rows: Sequence[PublishedMetric],
        cache: dict[str, dict[tuple[str, date], PublishedMetric]],
        metric_code: str,
        institution_code: str,
        period_end: date,
    ) -> PublishedMetric | None:
        index = cache.get(metric_code)
        if index is None:
            index = {
                (row.institution_code, row.period_end): row
                for row in rows_for_metric(rows, metric_code)
            }
            cache[metric_code] = index
        return index.get((institution_code, period_end))

    def needs_driver(alert: TriggeredAlert) -> bool:
        return (
            not isinstance(alert.facts, MissingValueFacts)
            and driver_spec_for_metric(document, alert.metric_code) is not None
        )

    def alert_source_rows(alert: TriggeredAlert) -> list[PublishedMetric]:
        previous_month = alert.period_end.replace(day=1) - timedelta(days=1)
        source_rows: list[PublishedMetric] = []
        for needed_period in (previous_month, alert.period_end):
            source_row = indexed_row(
                visible_metrics,
                visible_row_indexes,
                alert.metric_code,
                alert.institution_code,
                needed_period,
            )
            if source_row is not None:
                source_rows.append(source_row)
        return source_rows

    needed_rows: dict[tuple[str, str, date], PublishedMetric] = {}
    for alert in result.alerts:
        if not needs_driver(alert):
            continue
        for source_row in alert_source_rows(alert):
            key = (
                source_row.metric_code,
                source_row.institution_code,
                source_row.period_end,
            )
            needed_rows[key] = source_row
    details_by_key: dict[tuple[str, str, date], PublishedMetric] = {}
    batch_failed = False
    if needed_rows:
        try:
            details_by_key = _load_metric_details(
                base_url, publishable_key, tuple(needed_rows.values())
            )
        except PublishedDataChangedError as error:
            _retry_after_published_change(can_retry_after_change)
            _LOGGER.warning("Published metric detail could not be loaded: %s", error)
            batch_failed = True
        except DashboardDataError as error:
            _LOGGER.warning("Published metric detail could not be loaded: %s", error)
            batch_failed = True

    if result.alerts:
        lines: list[str] = []
        for alert in result.alerts:
            row = indexed_row(
                all_metrics,
                alert_row_indexes,
                alert.metric_code,
                alert.institution_code,
                alert.period_end,
            )
            display_format = row.display_format if row is not None else "percent"
            decimal_places = row.display_decimal_places if row is not None else 2
            sentence = format_alert_sentence_es(
                alert,
                bank_label=escaped_labels.get(alert.institution_code, alert.institution_code),
                metric_fallback_label=metric_fallbacks.get(alert.metric_code, alert.metric_code),
                display_format=display_format,
                display_decimal_places=decimal_places,
            )
            driver_result = None
            if needs_driver(alert):
                source_rows = alert_source_rows(alert)
                if batch_failed and source_rows:
                    st.error(_LOAD_ERROR_TEXT)
                else:
                    driver_rows = [
                        details_by_key[
                            (
                                source_row.metric_code,
                                source_row.institution_code,
                                source_row.period_end,
                            )
                        ]
                        for source_row in source_rows
                    ]
                    driver_result = alert_ratio_driver(
                        tuple(driver_rows), alert, document
                    )
            driver_sentence = (
                format_driver_sentence_es(
                    driver_result,
                    metric_institution_code=alert.institution_code,
                    display_format=display_format,
                    display_decimal_places=decimal_places,
                )
                if driver_result is not None
                else None
            )
            combined = f"{sentence} {driver_sentence}" if driver_sentence is not None else sentence
            lines.append(f"- {combined}")
        st.markdown("\n".join(lines))
    else:
        st.markdown(format_no_alerts_es(result))

    st.markdown(format_alerts_coverage_es(result))
    st.markdown(ALERTS_NEUTRALITY_NOTE_ES)

    if result.not_evaluated:
        with st.expander("Revisiones no evaluadas"):
            st.markdown(
                format_alerts_not_evaluated_es(
                    result,
                    bank_labels=escaped_labels,
                    metric_fallbacks=metric_fallbacks,
                )
            )

    with st.expander("Definiciones de alertas y descomposición"):
        st.markdown(format_alerts_definitions_es(document))
    return details_by_key


def _render_ranking_section(
    selected_code: str,
    all_metrics: Sequence[PublishedMetric],
    visible_metrics: Sequence[PublishedMetric],
    hidden_metrics: Sequence[PublishedMetric],
    month_rows: Sequence[PublishedMetric],
    selected_month: date,
    analytics_config: LoadedAnalyticsConfig,
) -> None:
    if analytics_config.document is None:
        return
    definition = ranking_definition_for_metric(analytics_config.document, selected_code)
    st.subheader("Ranking de bancos cubiertos")
    if definition is None:
        st.markdown("Este indicador no tiene un ranking definido.")
        return

    result = month_bank_ranking(
        visible_metrics, selected_month, definition, metric_code=selected_code
    )
    hidden_codes = {
        row.institution_code
        for row in rows_for_month(rows_for_metric(hidden_metrics, selected_code), selected_month)
    }
    if hidden_codes:
        all_covered_banks = institutions_for_metric(all_metrics)
        result = replace(
            result,
            banks_covered=len(all_covered_banks),
            missing_value_banks=tuple(
                code for code in result.missing_value_banks if code not in hidden_codes
            ),
        )
    rows_by_code = {row.institution_code: row for row in month_rows}
    covered_banks = institutions_for_metric(all_metrics)
    labels_by_code = {bank.institution_code: bank.institution_label for bank in covered_banks}
    escaped_labels = {code: _markdown_text(label) for code, label in labels_by_code.items()}

    if result.entries:
        ranking_df = pd.DataFrame(
            {
                "Posición": [entry.position for entry in result.entries],
                "Banco": [labels_by_code[entry.institution_code] for entry in result.entries],
                "Valor": [
                    format_metric_value(rows_by_code[entry.institution_code])
                    for entry in result.entries
                ],
            }
        )
        st.dataframe(ranking_df, hide_index=True)

    st.markdown(format_ranking_coverage_es(result, definition))
    if result.entries and ranking_has_rounded_display_collision(result, rows_by_code):
        st.markdown(RANKING_ROUNDED_DISPLAY_NOTE_ES)
    excluded_line = format_ranking_excluded_banks_es(result, rows_by_code, escaped_labels)
    if excluded_line is not None:
        st.markdown(excluded_line)
    missing_line = format_ranking_missing_banks_es(result, escaped_labels)
    if missing_line is not None:
        st.markdown(missing_line)
    if hidden_codes:
        names = ", ".join(escaped_labels[code] for code in sorted(hidden_codes))
        st.markdown(f"Fuera del ranking por monto muy bajo para calcular: {names}.")
    if result.entries:
        st.markdown(RANKING_SCOPE_NOTE_ES)

    scope_fallback = next(
        (
            row.reporting_scope_label
            for row in month_rows
            if row.reporting_scope_code == result.reporting_scope_code
        ),
        None,
    )
    with st.expander("Definición del ranking"):
        st.markdown(
            format_ranking_definition_es(definition, result, scope_label=scope_fallback)
        )


def _render_lineage_expander(
    selected_row: PublishedMetric | None,
    bank_label: str,
    selected_month: date,
    *,
    percentile_definition: PercentileDefinition | None = None,
    percentile_result: HistoricalPercentileResult | None = None,
    low_amount_months: Collection[date] = (),
    low_amount: bool = False,
) -> None:
    with st.expander("De dónde sale este dato"):
        if selected_row is None:
            st.info(
                f"Sin dato publicado para {_markdown_text(bank_label)} "
                f"en {format_month_es(selected_month)}."
            )
            if percentile_definition is not None and percentile_result is not None:
                st.markdown(
                    format_percentile_definition_es(
                        percentile_definition,
                        percentile_result,
                        low_amount_months=low_amount_months,
                    )
                )
            return

        if low_amount:
            st.markdown(f"{LOW_AMOUNT_TEXT_ES.capitalize()}.")
        scope_label = display_scope_label(
            selected_row.reporting_scope_code,
            selected_row.reporting_scope_label,
        )
        comparability_label = display_comparability_label(selected_row.comparability)
        st.markdown(
            f"- **Alcance:** {_markdown_text(scope_label)}\n"
            f"- **Comparabilidad:** {comparability_label}\n"
            f"- **Versión de definición:** {selected_row.metric_definition_version}\n"
            f"- **Metodología:** {_markdown_text(selected_row.methodology_description)}\n"
            f"- **Calculado:** {format_mexico_city_time(selected_row.calculated_at)}\n"
            f"- **Publicado:** {format_mexico_city_time(selected_row.published_at)}"
        )

        if percentile_definition is not None and percentile_result is not None:
            st.markdown(
                format_percentile_definition_es(
                    percentile_definition,
                    percentile_result,
                    low_amount_months=low_amount_months,
                )
            )

        has_external_institution = any(
            item.institution_code is not None
            and item.institution_code != selected_row.institution_code
            for item in selected_row.inputs
        )
        has_other_period = any(
            item.period_end is not None and item.period_end != selected_row.period_end
            for item in selected_row.inputs
        )
        input_columns: dict[str, Sequence[object]] = {
            "Concepto": [
                display_concept_label(item.concept_code) for item in selected_row.inputs
            ],
        }
        if has_external_institution:
            input_columns["Institución"] = [
                selected_row.institution_label
                if item.institution_code is None
                or item.institution_code == selected_row.institution_code
                else display_institution_label(item.institution_code)
                for item in selected_row.inputs
            ]
        if has_other_period:
            input_columns["Mes"] = [
                format_month_es(item.period_end or selected_row.period_end)
                for item in selected_row.inputs
            ]
        input_columns.update(
            {
                "Valor": [
                    format_exact_amount(item.value, item.unit_code)
                    for item in selected_row.inputs
                ],
                "Comparabilidad": [
                    display_comparability_label(item.comparability)
                    for item in selected_row.inputs
                ],
                "Aceptado por": [
                    display_accepted_by_label(item.accepted_by)
                    for item in selected_row.inputs
                ],
                "Aceptado el": [
                    format_mexico_city_time(item.accepted_at) for item in selected_row.inputs
                ],
                "Registro en la fuente": [
                    item.registration_code for item in selected_row.inputs
                ],
                "Concepto en la fuente": [
                    item.source_concept_code for item in selected_row.inputs
                ],
                "Versión del mapeo": [item.mapping_version for item in selected_row.inputs],
                "Archivo fuente": [item.source_url for item in selected_row.inputs],
                "SHA-256": [item.source_sha256 for item in selected_row.inputs],
                "Posición en el archivo": [
                    format_source_locator(item.source_locator) for item in selected_row.inputs
                ],
            }
        )
        inputs_df = pd.DataFrame(input_columns)
        # Only web addresses become links; anything else stays as plain text.
        is_web = all(
            item.source_url.startswith(("https://", "http://")) for item in selected_row.inputs
        )
        source_column = st.column_config.LinkColumn if is_web else st.column_config.TextColumn
        st.dataframe(
            inputs_df,
            hide_index=True,
            column_config={"Archivo fuente": source_column("Archivo fuente")},
        )


def _render_official_indicators_view(
    view: str, base_url: str, publishable_key: str
) -> None:
    codes = _INDICATOR_CODES_BY_VIEW[view]
    try:
        rows, read_at = _load_indicators_cached(base_url, publishable_key, codes)
    except DashboardDataError as error:
        # These messages never contain the key, the address, or the response.
        _LOGGER.warning("Official indicators could not be loaded: %s", error)
        st.error(
            "No fue posible cargar los indicadores publicados en este momento. "
            "Intenta de nuevo más tarde."
        )
        return
    if rows:
        st.caption(
            f"Datos consultados: {format_mexico_city_time(read_at)}. "
            "Un cambio puede tardar hasta 10 minutos en verse al recargar."
        )
    if view == _VIEW_BANK_CAPITAL:
        render_bank_capital(rows)
    elif view == _VIEW_SOFIPOS:
        render_sofipos(rows)
    else:
        render_cetes_inflation_udi(rows)


def _render_bank_section(
    selected_code: str,
    all_metrics: Sequence[PublishedMetric],
    visible_metric_rows: Sequence[PublishedMetric],
    hidden_metric_rows: Sequence[PublishedMetric],
    visible_month_rows: Sequence[PublishedMetric],
    hidden_month_rows: Sequence[PublishedMetric],
    selected_month: date,
    analytics_config: LoadedAnalyticsConfig,
    base_url: str,
    publishable_key: str,
    alert_details: Mapping[tuple[str, str, date], PublishedMetric],
    can_retry_after_change: bool,
) -> None:
    st.subheader("Detalle por banco")
    all_metric_rows = (*visible_metric_rows, *hidden_metric_rows)
    banks = institutions_for_metric(all_metrics, metric_code=selected_code)
    code_by_label = _unique_label_map(
        [(bank.institution_code, bank.institution_label) for bank in banks]
    )
    selected_bank_label = st.selectbox("Banco", options=tuple(code_by_label))
    selected_bank_code = code_by_label[selected_bank_label]

    series = institution_series(all_metric_rows, selected_bank_code)
    hidden_periods = {
        row.period_end
        for row in hidden_metric_rows
        if row.institution_code == selected_bank_code
    }
    published = [
        row
        for row in visible_metric_rows
        if row.institution_code == selected_bank_code
    ]
    comparable = [row for row in published if row.comparability != "PROXY"]
    approximate = [row for row in published if row.comparability == "PROXY"]
    if len(comparable) == 1:
        st.markdown(
            f"**{_markdown_text(selected_bank_label)}** "
            f"({format_month_es(comparable[0].period_end)}): {format_metric_value(comparable[0])}"
        )
    elif comparable:
        st.plotly_chart(
            _build_line_chart(series, low_amount_periods=hidden_periods)
        )
    if approximate:
        values = ", ".join(
            f"{format_month_es(row.period_end)} {format_metric_value(row)}" for row in approximate
        )
        st.markdown(f"Valores aproximados, no comparables con los demás: {values}.")

    hidden_selected_row = next(
        (
            row
            for row in hidden_month_rows
            if row.institution_code == selected_bank_code
        ),
        None,
    )
    if hidden_selected_row is not None:
        st.markdown(
            f"**{_markdown_text(selected_bank_label)}** "
            f"({format_month_es(selected_month)}): {LOW_AMOUNT_TEXT_ES}."
        )

    percentile_definition: PercentileDefinition | None = None
    percentile_result: HistoricalPercentileResult | None = None
    if analytics_config.document is not None:
        percentile_definition = percentile_definition_for_metric(
            analytics_config.document, selected_code
        )
        if percentile_definition is not None:
            percentile_result = bank_historical_percentile(
                visible_metric_rows,
                selected_bank_code,
                selected_month,
                percentile_definition,
            )
            st.markdown(
                format_percentile_summary_es(
                    percentile_result,
                    percentile_definition,
                    low_amount_months=hidden_periods,
                )
            )
            missing_line = format_percentile_missing_months_es(
                percentile_result,
                low_amount_months=hidden_periods,
            )
            if missing_line is not None:
                st.markdown(missing_line)
        else:
            st.markdown("Este indicador no tiene un percentil histórico definido.")

    selected_row = next(
        (row for row in visible_month_rows if row.institution_code == selected_bank_code),
        hidden_selected_row,
    )
    if selected_row is None:
        _render_lineage_expander(
            None,
            selected_bank_label,
            selected_month,
            percentile_definition=percentile_definition,
            percentile_result=percentile_result,
            low_amount_months=hidden_periods,
            low_amount=False,
        )
        return
    selected_key = (
        selected_row.metric_code,
        selected_row.institution_code,
        selected_row.period_end,
    )
    detail_row = alert_details.get(selected_key)
    if detail_row is None:
        try:
            detail_row = _load_metric_details(
                base_url, publishable_key, (selected_row,)
            )[selected_key]
        except PublishedDataChangedError as error:
            _retry_after_published_change(can_retry_after_change)
            _LOGGER.warning("Published metric detail could not be loaded: %s", error)
            st.error(_LOAD_ERROR_TEXT)
            return
        except DashboardDataError as error:
            _LOGGER.warning("Published metric detail could not be loaded: %s", error)
            st.error(_LOAD_ERROR_TEXT)
            return
    lineage_row = selected_row.model_copy(update={"inputs": detail_row.inputs})
    _render_lineage_expander(
        lineage_row,
        selected_bank_label,
        selected_month,
        percentile_definition=percentile_definition,
        percentile_result=percentile_result,
        low_amount_months=hidden_periods,
        low_amount=selected_row is not None and hidden_selected_row is selected_row,
    )


def _render_month_table(
    month_rows: Sequence[PublishedMetric],
    hidden_month_rows: Sequence[PublishedMetric],
    metric_code: str,
    selected_month: date,
) -> None:
    st.subheader("Tabla del mes")
    ordered_hidden = sorted(
        hidden_month_rows,
        key=lambda row: (row.institution_label.casefold(), row.institution_code),
    )
    month_df = pd.DataFrame(
        {
            "Banco": [row.institution_label for row in month_rows]
            + [row.institution_label for row in ordered_hidden],
            "Valor": [format_metric_value(row) for row in month_rows]
            + [LOW_AMOUNT_TEXT_ES for _ in ordered_hidden],
            "Valor exacto": [format(row.metric_value, "f") for row in month_rows]
            + ["" for _ in ordered_hidden],
            "Unidad": [row.output_unit_code for row in month_rows]
            + [row.output_unit_code for row in ordered_hidden],
            "Alcance": [
                display_scope_label(row.reporting_scope_code, row.reporting_scope_label)
                for row in month_rows
            ]
            + [
                display_scope_label(row.reporting_scope_code, row.reporting_scope_label)
                for row in ordered_hidden
            ],
            "Comparabilidad": [
                display_comparability_label(row.comparability) for row in month_rows
            ]
            + [display_comparability_label(row.comparability) for row in ordered_hidden],
            "Versión": [row.metric_definition_version for row in month_rows]
            + [row.metric_definition_version for row in ordered_hidden],
        }
    )
    st.dataframe(month_df, hide_index=True)
    st.download_button(
        label="Descargar CSV del mes",
        # Excel needs the BOM.
        data=build_month_csv(month_rows, ordered_hidden).encode("utf-8-sig"),
        file_name=f"{metric_code}_{selected_month.isoformat()}.csv",
        mime="text/csv",
    )


def main() -> None:
    st.set_page_config(page_title="Monitor Bancario", layout="wide")
    st.title("Monitor Bancario")
    st.caption(
        "Indicadores con datos públicos de la CNBV y del Banco de México. "
        "No es una publicación oficial de la CNBV ni del Banco de México."
    )
    can_retry_after_change = not bool(
        st.session_state.pop(_DATA_CHANGED_RETRY_KEY, False)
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

    view = st.radio(
        "Qué quieres ver",
        options=_VIEW_OPTIONS,
        index=0,
        horizontal=True,
    )
    if view != _VIEW_BANK_METRICS:
        _render_official_indicators_view(view, supabase_url, publishable_key)
        return

    try:
        loaded, read_at = _load_metrics_cached(supabase_url, publishable_key)
    except DashboardDataError as error:
        # These messages never contain the key, the address, or the response.
        _LOGGER.warning("Published metrics could not be loaded: %s", error)
        st.error(_LOAD_ERROR_TEXT)
        return

    metrics = with_unique_labels(loaded)
    if not metrics:
        st.info("Todavía no hay datos publicados disponibles.")
        return

    st.caption(
        f"Datos consultados: {format_mexico_city_time(read_at)}. "
        "Un cambio puede tardar hasta 10 minutos en verse al recargar."
    )
    analytics_config = _load_analytics_cached(str(DEFAULT_ANALYTICS_PATH))
    document = analytics_config.document
    merged_metrics = (
        metrics if isinstance(metrics, PublishedMetricRows) else PublishedMetricRows(metrics)
    )
    loaded_codes: tuple[str, ...] = ()
    visible_metrics: Sequence[PublishedMetric]
    hidden_metrics: Sequence[PublishedMetric]
    if document is not None:
        required_codes = set(minimum_amount_metric_codes(document))
        alert_codes = {
            code
            for definition in active_alert_definitions(document)
            for code in definition.metric_codes
        }
        loaded_codes = tuple(
            sorted(code for code in alert_codes if code in required_codes)
        )
        try:
            merged_metrics = _attach_light_inputs(
                supabase_url, publishable_key, metrics, loaded_codes
            )
            visible_metrics, hidden_metrics = _split_for_loaded_codes(
                merged_metrics, document, loaded_codes
            )
        except PublishedDataChangedError as error:
            _retry_after_published_change(can_retry_after_change)
            _LOGGER.warning("The minimum amount could not be applied: %s", error)
            st.error(_MINIMUM_ERROR_TEXT)
            return
        except DashboardDataError as error:
            _LOGGER.warning("The minimum amount could not be applied: %s", error)
            st.error(_MINIMUM_ERROR_TEXT)
            return
    else:
        required_codes = set()
        visible_metrics, hidden_metrics = metrics, ()
    selected_code, all_metric_rows, selected_month = _select_controls(metrics)
    if (
        document is not None
        and selected_code in required_codes
        and selected_code not in loaded_codes
    ):
        added_code = (selected_code,)
        try:
            merged_metrics = _attach_light_inputs(
                supabase_url, publishable_key, merged_metrics, added_code
            )
            loaded_codes = (*loaded_codes, *added_code)
            visible_metrics, hidden_metrics = _split_for_loaded_codes(
                merged_metrics, document, loaded_codes
            )
        except PublishedDataChangedError as error:
            _retry_after_published_change(can_retry_after_change)
            _LOGGER.warning("The minimum amount could not be applied: %s", error)
            st.error(_MINIMUM_ERROR_TEXT)
            return
        except DashboardDataError as error:
            _LOGGER.warning("The minimum amount could not be applied: %s", error)
            st.error(_MINIMUM_ERROR_TEXT)
            return
    metric_name = display_metric_label(selected_code, all_metric_rows[0].metric_label)
    st.subheader(metric_name)
    if analytics_config.document is not None:
        minimum_note = format_minimum_amount_note_es(analytics_config.document, selected_code)
        if minimum_note is not None:
            st.markdown(minimum_note)
    nominal_note = growth_nominal_note(selected_code)
    if nominal_note is not None:
        st.markdown(nominal_note)

    visible_metric_rows = rows_for_metric(visible_metrics, selected_code)
    hidden_metric_rows = rows_for_metric(hidden_metrics, selected_code)
    month_rows = rows_for_month(visible_metric_rows, selected_month)
    hidden_month_rows = rows_for_month(hidden_metric_rows, selected_month)
    missing_banks = missing_institutions_for_month(
        metrics, selected_month, metric_code=selected_code
    )
    total_banks = len(month_rows) + len(hidden_month_rows) + len(missing_banks)
    low_amount_banks = tuple(
        sorted(
            (
                InstitutionSummary(row.institution_code, row.institution_label)
                for row in hidden_month_rows
            ),
            key=lambda bank: (bank.institution_label.casefold(), bank.institution_code),
        )
    )

    _render_summary_tiles((*month_rows, *hidden_month_rows), total_banks, selected_month)
    _render_month_chart(selected_code, month_rows, missing_banks, low_amount_banks)
    if analytics_config.error_message is not None:
        st.warning(analytics_config.error_message)
    alert_details = _render_alerts_section(
        metrics,
        visible_metrics,
        hidden_metrics,
        selected_month,
        analytics_config,
        supabase_url,
        publishable_key,
        can_retry_after_change,
    )
    _render_ranking_section(
        selected_code,
        metrics,
        visible_metrics,
        hidden_metrics,
        month_rows,
        selected_month,
        analytics_config,
    )
    _render_bank_section(
        selected_code,
        metrics,
        visible_metric_rows,
        hidden_metric_rows,
        month_rows,
        hidden_month_rows,
        selected_month,
        analytics_config,
        supabase_url,
        publishable_key,
        alert_details,
        can_retry_after_change,
    )
    _render_month_table(month_rows, hidden_month_rows, selected_code, selected_month)


if __name__ == "__main__":
    main()
