"""Streamlit views for the published official indicators (ADR 0024)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal

import pandas as pd
import plotly.graph_objects as go  # type: ignore[import-untyped]
import streamlit as st

from mx_bank_monitor.dashboard.data import MEXICO_CITY_TZ, format_month_es
from mx_bank_monitor.dashboard.indicators import (
    BANXICO_SOURCE_CAPTION,
    CNBV_SOURCE_CAPTION,
    NO_OFFICIAL_ROWS_TEXT,
    TOTAL_SYSTEM_SUBJECT_CODE,
    IndicatorPoint,
    OfficialIndicator,
    available_months,
    display_subject_labels,
    format_date_es,
    format_mxn_millions,
    format_percent,
    format_udi,
    former_names,
    has_footnote_mark,
    latest_month,
    month_subject_labels,
    plotly_millions,
    plotly_value,
    rows_for_month,
    sofipo_status_text,
    subject_series,
)

_PRIMARY_COLOR = "#2a78d6"
_GRID_COLOR = "rgba(128,128,128,0.25)"
_SOFIPO_UNDER = Decimal("131")
_TEXT_OUTSIDE_LEGEND = "Dos archivos"
_TEXT_SINGLE_FILE = "Un solo archivo"

_INDICATOR_LABELS_ES: Mapping[str, str] = {
    "bank_icap": "ICAP",
    "bank_ccb": "Capital básico (CCB)",
    "bank_ccf": "Capital fundamental (CCF)",
    "sofipo_nicap": "NICAP",
    "sofipo_total_assets": "Activos",
    "sofipo_traditional_deposits": "Depósitos",
    "sofipo_net_income_ytd": "Resultado del año",
    "cetes_28d": "CETES 28 días (tasa anual)",
    "annual_inflation": "Inflación anual",
    "udi": "UDI",
}

_SOFIPO_HISTORY_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Activos", "sofipo_total_assets"),
    ("Depósitos", "sofipo_traditional_deposits"),
    ("Resultado del año", "sofipo_net_income_ytd"),
)

_BANXICO_TILES: tuple[tuple[str, str], ...] = (
    ("cetes_28d", "CETES 28 días (tasa anual)"),
    ("annual_inflation", "Inflación anual"),
    ("udi", "UDI"),
)


def _markdown_text(value: str) -> str:
    return re.sub(r"([\\`*_\[\]$<~:])", r"\\\1", value)


def _plotly_text(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;")


def _label_for(labels: Mapping[str, str], code: str) -> str:
    return labels.get(code, code)


def _unique_label_map(items: Sequence[tuple[str, str]]) -> dict[str, str]:
    counts: dict[str, int] = {}
    for _, label in items:
        counts[label] = counts.get(label, 0) + 1
    return {
        f"{label} ({code})" if counts[label] > 1 else label: code
        for code, label in items
    }


def _sorted_codes(
    codes: Sequence[str],
    labels: Mapping[str, str],
    *,
    last_code: str | None = None,
) -> list[str]:
    return sorted(
        set(codes),
        key=lambda code: (
            code == last_code,
            _label_for(labels, code).casefold(),
            code,
        ),
    )


def _percent_or_missing(value: Decimal | None) -> str:
    return "Sin dato" if value is None else format_percent(value)


def _render_source_expander(
    rows: Sequence[OfficialIndicator],
    *,
    period_end: date | None,
    subject_code: str | None,
    subject_label: str | None,
    indicator_code: str | None = None,
    missing_message: str = "Sin dato publicado para este mes y esta empresa.",
) -> None:
    with st.expander("De dónde sale"):
        if period_end is None or subject_code is None:
            st.info(missing_message)
            return
        matched = [
            row
            for row in rows
            if row.period_end == period_end
            and row.subject_code == subject_code
            and (indicator_code is None or row.indicator_code == indicator_code)
        ]
        if not matched:
            st.info(missing_message)
            return
        matched.sort(key=lambda row: row.indicator_code)
        safe_label = _markdown_text(
            subject_label if subject_label is not None else subject_code
        )
        st.markdown(
            f"- **Mes:** {format_month_es(period_end)}\n"
            f"- **Sujeto:** {safe_label}"
        )
        records: list[dict[str, str]] = []
        for row in matched:
            indicator_label = _INDICATOR_LABELS_ES.get(row.indicator_code, row.indicator_code)
            for source in row.sources:
                records.append(
                    {
                        "Indicador": indicator_label,
                        "Archivo": source.file_name,
                        "Posición": source.locator,
                    }
                )
        st.dataframe(pd.DataFrame(records), hide_index=True)


def _line_chart(
    x_labels: Sequence[str],
    y_values: Sequence[float | None],
    hover_values: Sequence[str | None],
    *,
    tick_suffix: str = "",
    threshold: float | None = None,
    threshold_label: str | None = None,
    yaxis_title: str | None = None,
) -> go.Figure:
    safe_x = [_plotly_text(label) for label in x_labels]
    safe_hover = [None if value is None else _plotly_text(value) for value in hover_values]
    fig = go.Figure(
        data=[
            go.Scatter(
                x=safe_x,
                y=list(y_values),
                mode="lines+markers",
                connectgaps=False,
                line={"color": _PRIMARY_COLOR, "width": 2},
                marker={"color": _PRIMARY_COLOR, "size": 8},
                customdata=safe_hover,
                hovertemplate="%{x}: %{customdata}<extra></extra>",
            )
        ]
    )
    _apply_line_layout(
        fig,
        safe_x,
        tick_suffix=tick_suffix,
        threshold=threshold,
        threshold_label=threshold_label,
        yaxis_title=yaxis_title,
        showlegend=False,
    )
    return fig


def _apply_line_layout(
    fig: go.Figure,
    x_labels: Sequence[str],
    *,
    tick_suffix: str,
    threshold: float | None,
    threshold_label: str | None = None,
    yaxis_title: str | None,
    showlegend: bool,
) -> None:
    yaxis: dict[str, object] = {
        "title": yaxis_title,
        "showgrid": True,
        "gridcolor": _GRID_COLOR,
        "zeroline": False,
        "tickformat": ",",
        "ticksuffix": tick_suffix,
    }
    fig.update_layout(
        showlegend=showlegend,
        height=300,
        margin={"l": 10, "r": 20, "t": 20, "b": 20},
        plot_bgcolor="rgba(0,0,0,0)",
        paper_bgcolor="rgba(0,0,0,0)",
        xaxis={
            "title": None,
            "type": "category",
            "categoryorder": "array",
            "categoryarray": list(x_labels),
            "showgrid": False,
            "dtick": max(1, len(x_labels) // 8),
        },
        yaxis=yaxis,
    )
    if threshold is not None:
        fig.add_shape(
            type="line",
            xref="paper",
            x0=0,
            x1=1,
            yref="y",
            y0=threshold,
            y1=threshold,
            line={"color": "#888888", "width": 1, "dash": "dash"},
        )
        fig.add_annotation(
            xref="paper",
            x=1,
            yref="y",
            y=threshold,
            xanchor="right",
            yanchor="bottom",
            text=threshold_label if threshold_label is not None else f"{threshold:g}%",
            showarrow=False,
            font={"size": 11, "color": "#888888"},
        )


def _bank_icap_chart(series: Sequence[IndicatorPoint]) -> go.Figure:
    points = list(series)
    x_all = [_plotly_text(format_month_es(point.period_end)) for point in points]
    line_y: list[float | None] = []
    line_hover: list[str | None] = []
    verified_x: list[str] = []
    verified_y: list[float] = []
    verified_hover: list[str] = []
    single_x: list[str] = []
    single_y: list[float] = []
    single_hover: list[str] = []
    for label, point in zip(x_all, points, strict=True):
        row = point.indicator
        if point.value is None:
            line_y.append(None)
            line_hover.append(None)
            continue
        value_y = plotly_value(point.value)
        value_hover = _plotly_text(format_percent(point.value))
        line_y.append(value_y)
        line_hover.append(value_hover)
        is_single = row is not None and row.verification_status == "single_file"
        if is_single:
            single_x.append(label)
            single_y.append(value_y)
            single_hover.append(value_hover)
        else:
            verified_x.append(label)
            verified_y.append(value_y)
            verified_hover.append(value_hover)

    line_trace = go.Scatter(
        name="ICAP",
        x=x_all,
        y=line_y,
        mode="lines",
        connectgaps=False,
        line={"color": _PRIMARY_COLOR, "width": 2},
        customdata=line_hover,
        hovertemplate="%{x}: %{customdata}<extra></extra>",
    )
    if not single_x:
        line_trace.mode = "lines+markers"
        line_trace.marker = {"color": _PRIMARY_COLOR, "size": 8}
        fig = go.Figure(data=[line_trace])
        _apply_line_layout(
            fig,
            x_all,
            tick_suffix="%",
            threshold=10.5,
            threshold_label="10.5%",
            yaxis_title=None,
            showlegend=False,
        )
        return fig

    traces: list[go.Scatter] = [
        line_trace,
        go.Scatter(
            name=_TEXT_OUTSIDE_LEGEND,
            x=verified_x,
            y=verified_y,
            mode="markers",
            marker={"color": _PRIMARY_COLOR, "size": 8},
            customdata=verified_hover,
            hovertemplate="%{x}: %{customdata}<extra></extra>",
        ),
        go.Scatter(
            name=_TEXT_SINGLE_FILE,
            x=single_x,
            y=single_y,
            mode="markers",
            marker={
                "symbol": "circle-open",
                "size": 12,
                "color": _PRIMARY_COLOR,
                "line": {"width": 2, "color": _PRIMARY_COLOR},
            },
            customdata=single_hover,
            hovertemplate="%{x}: %{customdata}<extra></extra>",
        ),
    ]
    fig = go.Figure(data=traces)
    _apply_line_layout(
        fig,
        x_all,
        tick_suffix="%",
        threshold=10.5,
        threshold_label="10.5%",
        yaxis_title=None,
        showlegend=True,
    )
    return fig


def _verification_label(row: OfficialIndicator | None) -> str:
    if row is None:
        return "Sin dato"
    if row.verification_status == "verified_two_files":
        return "Dos archivos coinciden"
    if row.verification_status == "single_file":
        return "Un solo archivo"
    return "Sin dato"


def render_bank_capital(rows: Sequence[OfficialIndicator]) -> None:
    """Render the bank capital view (ICAP, CCB, and CCF)."""
    if not rows:
        st.caption(CNBV_SOURCE_CAPTION)
        st.info(NO_OFFICIAL_ROWS_TEXT)
        return

    st.markdown(
        "El ICAP compara el capital de un banco con los riesgos que toma. "
        "La referencia general es 10.5%. Los bancos más grandes deben tener más."
    )
    months = available_months(rows)
    month_by_label = {format_month_es(month): month for month in months}
    selected_month_label = st.selectbox("Mes", options=tuple(month_by_label))
    selected_month = month_by_label[selected_month_label]
    labels = display_subject_labels(rows)
    month_rows = rows_for_month(rows, selected_month)
    month_labels = month_subject_labels(rows, selected_month)
    by_key = {
        (row.subject_code, row.indicator_code): row for row in month_rows
    }
    codes = _sorted_codes(
        [row.subject_code for row in month_rows],
        month_labels,
        last_code=TOTAL_SYSTEM_SUBJECT_CODE,
    )
    table_records: list[dict[str, str]] = []
    for code in codes:
        icap = by_key.get((code, "bank_icap"))
        ccb = by_key.get((code, "bank_ccb"))
        ccf = by_key.get((code, "bank_ccf"))
        category_row = icap or ccb or ccf
        category = "Sin dato"
        if category_row is not None and category_row.category is not None:
            category = category_row.category
        status_row = icap or ccb or ccf
        table_records.append(
            {
                "Banco": _label_for(month_labels, code),
                "ICAP": _percent_or_missing(
                    icap.indicator_value if icap is not None else None
                ),
                "Capital básico (CCB)": _percent_or_missing(
                    ccb.indicator_value if ccb is not None else None
                ),
                "Capital fundamental (CCF)": _percent_or_missing(
                    ccf.indicator_value if ccf is not None else None
                ),
                "Categoría": category,
                "Comprobación": _verification_label(status_row),
            }
        )
    if any(row.verification_status == "single_file" for row in month_rows):
        st.warning(
            "Los datos de este mes salen de un solo archivo de la CNBV. "
            "No pudimos compararlos con un segundo archivo."
        )

    st.dataframe(pd.DataFrame(table_records), hide_index=True)

    all_codes = _sorted_codes(
        [row.subject_code for row in rows],
        labels,
        last_code=TOTAL_SYSTEM_SUBJECT_CODE,
    )
    code_by_label = _unique_label_map(
        [(code, _label_for(labels, code)) for code in all_codes]
    )
    selected_label = st.selectbox("Banco", options=tuple(code_by_label))
    selected_code = code_by_label[selected_label]
    selected_name = _label_for(labels, selected_code)
    former = former_names(rows, selected_code)
    if former:
        st.caption(f"Antes: {', '.join(_markdown_text(name) for name in former)}.")
    series = subject_series(rows, selected_code, indicator_code="bank_icap")
    if series:
        st.plotly_chart(_bank_icap_chart(series))
    else:
        st.info(
            f"Sin dato de ICAP para {_markdown_text(selected_name)} en la historia publicada."
        )

    single_file_months = len(
        {
            row.period_end
            for row in rows
            if row.verification_status == "single_file"
        }
    )
    st.caption(f"Meses con un solo archivo: {single_file_months}.")
    st.caption(CNBV_SOURCE_CAPTION)
    _render_source_expander(
        rows,
        period_end=selected_month,
        subject_code=selected_code,
        subject_label=selected_name,
        missing_message=(
            f"Sin dato publicado para {_markdown_text(selected_name)} "
            f"en {format_month_es(selected_month)}."
        ),
    )


def _sofipo_status(row: OfficialIndicator) -> tuple[str, str]:
    value_text = (
        "Sin dato" if row.indicator_value is None else format_percent(row.indicator_value)
    )
    return value_text, sofipo_status_text(row)


def _sofipo_category_number(category: str | None) -> str | None:
    if category is None:
        return None
    cleaned = category.strip().upper()
    return {"I": "1", "II": "2", "III": "3", "IV": "4", "V": "5"}.get(cleaned, cleaned)


def _lower_first(text: str) -> str:
    if not text:
        return text
    return text[:1].lower() + text[1:]


def _last_verified_nicap_before(
    rows: Sequence[OfficialIndicator],
    subject_code: str,
    month: date,
) -> OfficialIndicator | None:
    candidates = [
        row
        for row in rows
        if row.subject_code == subject_code
        and row.indicator_code == "sofipo_nicap"
        and row.period_end < month
        and row.indicator_value is not None
        and row.verification_status == "verified"
    ]
    return max(candidates, key=lambda row: row.period_end, default=None)


def render_sofipos(rows: Sequence[OfficialIndicator]) -> None:
    """Render the SOFIPO NICAP and historical series view."""
    nicap_rows = [row for row in rows if row.indicator_code == "sofipo_nicap"]
    if not rows or not nicap_rows:
        st.caption(CNBV_SOURCE_CAPTION)
        st.info(NO_OFFICIAL_ROWS_TEXT)
        return

    st.markdown(
        "El NICAP compara el capital de una SOFIPO con el mínimo que pide la ley. "
        "Con 131% o más está en categoría 1, la mejor. Entre 100% y 130% la autoridad "
        "pide medidas para corregir. Abajo de 100% el capital no alcanza el mínimo."
    )
    months = available_months(nicap_rows)
    month_by_label = {format_month_es(month): month for month in months}
    selected_month_label = st.selectbox("Mes", options=tuple(month_by_label))
    selected_month = month_by_label[selected_month_label]
    labels = display_subject_labels(rows)
    # One month can carry two names, one per CNBV file: use the one of the NICAP file.
    month_labels = month_subject_labels(nicap_rows, selected_month)
    month_rows = rows_for_month(nicap_rows, selected_month)
    month_rows = tuple(
        sorted(
            month_rows,
            key=lambda row: (
                _label_for(month_labels, row.subject_code).casefold(),
                row.subject_code,
            ),
        )
    )

    under_rows = [
        row
        for row in month_rows
        if row.indicator_value is not None and row.indicator_value < _SOFIPO_UNDER
    ]
    if under_rows:
        under_parts = [
            f"{_markdown_text(_label_for(month_labels, row.subject_code))} "
            f"({format_percent(row.indicator_value)})"
            for row in under_rows
            if row.indicator_value is not None
        ]
        st.warning(
            f"SOFIPOs con NICAP abajo de 131% en {format_month_es(selected_month)}: "
            f"{', '.join(under_parts)}."
        )

    category_rows = [
        row
        for row in month_rows
        if row.indicator_value is None
        and _sofipo_category_number(row.category) in {"2", "3", "4"}
    ]
    if category_rows:
        category_parts = [
            f"{_markdown_text(_label_for(month_labels, row.subject_code))} "
            f"(categoría {row.category})"
            for row in category_rows
        ]
        st.warning(
            "Sin número comprobado, pero la CNBV las puso en una categoría distinta "
            f"de la 1: {', '.join(category_parts)}."
        )

    with_value_rows = [row for row in month_rows if row.indicator_value is not None]
    without_value_rows = [row for row in month_rows if row.indicator_value is None]
    if not under_rows:
        if not without_value_rows:
            st.markdown("Ninguna SOFIPO de la lista está abajo de 131% en este mes.")
        else:
            st.markdown(
                f"Entre las {len(with_value_rows)} SOFIPOs con número comprobado, "
                f"ninguna está abajo de 131%. De {len(without_value_rows)} no tenemos un número."
            )

    unverified_rows = [
        row for row in month_rows if row.verification_status == "not_verified"
    ]
    if unverified_rows:
        unverified_names = ", ".join(
            _markdown_text(_label_for(month_labels, row.subject_code))
            for row in unverified_rows
        )
        st.markdown(f"No pudimos comprobar el número de: {unverified_names}.")

    unavailable_rows = [
        row for row in month_rows if row.verification_status == "not_available"
    ]
    if unavailable_rows:
        unavailable_parts: list[str] = []
        for row in unavailable_rows:
            name = _markdown_text(_label_for(month_labels, row.subject_code))
            state = _lower_first(sofipo_status_text(row))
            last = _last_verified_nicap_before(
                nicap_rows, row.subject_code, selected_month
            )
            if last is not None and last.indicator_value is not None:
                state = (
                    f"{state}; último número: {format_percent(last.indicator_value)} "
                    f"en {format_month_es(last.period_end)}"
                )
            unavailable_parts.append(f"{name} ({state})")
        st.markdown(f"Sin número este mes: {', '.join(unavailable_parts)}.")

    selected_index = months.index(selected_month)
    if selected_index + 1 < len(months):
        previous_month = months[selected_index + 1]
        previous_labels = month_subject_labels(nicap_rows, previous_month)
        previous_codes = {
            row.subject_code for row in rows_for_month(nicap_rows, previous_month)
        }
        current_codes = {row.subject_code for row in month_rows}
        dropped_codes = sorted(
            previous_codes - current_codes,
            key=lambda code: (
                _label_for(previous_labels, code).casefold(),
                code,
            ),
        )
        if dropped_codes:
            dropped_names = ", ".join(
                _markdown_text(_label_for(previous_labels, code))
                for code in dropped_codes
            )
            st.markdown(
                "Estaban en la lista del mes anterior y no en la de este mes: "
                f"{dropped_names}. Puede pasar por varias razones, por ejemplo si una "
                "SOFIPO se convierte en banco o deja de operar."
            )

    table_records: list[dict[str, str]] = []
    for row in month_rows:
        nicap_text, estado = _sofipo_status(row)
        category = row.category if row.category is not None else "Sin dato"
        table_records.append(
            {
                "SOFIPO": _label_for(month_labels, row.subject_code),
                "NICAP": nicap_text,
                "Categoría": category,
                "Estado": estado,
            }
        )
    st.dataframe(pd.DataFrame(table_records), hide_index=True)
    if any(has_footnote_mark(row.subject_label) for row in month_rows):
        st.caption(
            "Las notas de la CNBV explican casos especiales, por ejemplo un dato en "
            "revisión. Lee el archivo original."
        )

    company_codes = _sorted_codes([row.subject_code for row in nicap_rows], labels)
    company_by_label = _unique_label_map(
        [(code, _label_for(labels, code)) for code in company_codes]
    )
    selected_label = st.selectbox("SOFIPO", options=tuple(company_by_label))
    selected_code = company_by_label[selected_label]
    selected_name = _label_for(labels, selected_code)
    former = former_names(rows, selected_code)
    if former:
        st.caption(f"Antes: {', '.join(_markdown_text(name) for name in former)}.")

    selected_nicap_rows = [
        row for row in nicap_rows if row.subject_code == selected_code
    ]
    last_nicap = max(
        selected_nicap_rows, key=lambda row: row.period_end, default=None
    )
    if last_nicap is not None and last_nicap.period_end < months[0]:
        info = (
            "Último mes en la lista de la CNBV: "
            f"{format_month_es(last_nicap.period_end)}."
        )
        last_verified = max(
            (
                row
                for row in selected_nicap_rows
                if row.indicator_value is not None
                and row.verification_status == "verified"
            ),
            key=lambda row: row.period_end,
            default=None,
        )
        if last_verified is not None and last_verified.indicator_value is not None:
            info += (
                f" Último número comprobado: "
                f"{format_percent(last_verified.indicator_value)}, "
                f"de {format_month_es(last_verified.period_end)}."
            )
        st.info(info)

    series = subject_series(rows, selected_code, indicator_code="sofipo_nicap")
    if series:
        x_labels = [format_month_es(point.period_end) for point in series]
        y_values = [
            plotly_value(point.value) if point.value is not None else None
            for point in series
        ]
        hover_values = [
            _plotly_text(format_percent(point.value))
            if point.value is not None
            else None
            for point in series
        ]
        st.plotly_chart(
            _line_chart(
                x_labels,
                y_values,
                hover_values,
                tick_suffix="%",
                threshold=131.0,
                threshold_label="131%",
            )
        )
        below = sum(
            1
            for point in series
            if point.value is not None and point.value < _SOFIPO_UNDER
        )
        total = sum(1 for point in series if point.value is not None)
        st.markdown(f"Meses abajo de 131%: {below} de {total} meses con dato.")
        without_number = sum(
            1 for point in series if point.indicator is not None and point.value is None
        )
        if without_number:
            st.markdown(f"Meses sin un número comprobado: {without_number}.")
    else:
        st.info(f"Sin dato de NICAP para {_markdown_text(selected_name)}.")

    history_labels = tuple(label for label, _ in _SOFIPO_HISTORY_OPTIONS)
    history_by_label = dict(_SOFIPO_HISTORY_OPTIONS)
    selected_history_label = st.selectbox("Historia", options=history_labels)
    history_code = history_by_label[selected_history_label]
    history_series = subject_series(rows, selected_code, indicator_code=history_code)
    if history_series:
        history_x = [format_month_es(point.period_end) for point in history_series]
        history_y = [
            plotly_millions(point.value) if point.value is not None else None
            for point in history_series
        ]
        history_hover = [
            _plotly_text(format_mxn_millions(point.value))
            if point.value is not None
            else None
            for point in history_series
        ]
        st.plotly_chart(
            _line_chart(
                history_x,
                history_y,
                history_hover,
                yaxis_title="Millones de pesos",
            )
        )
    else:
        st.info(
            f"Sin historia de {selected_history_label.lower()} para "
            f"{_markdown_text(selected_name)}."
        )
    history_end = latest_month(
        [
            row
            for row in rows
            if row.subject_code == selected_code
            and row.indicator_code == history_code
            and row.indicator_value is not None
        ]
    )
    if history_end is not None:
        st.caption(f"Esta gráfica termina en {format_month_es(history_end)}.")

    st.caption(CNBV_SOURCE_CAPTION)
    _render_source_expander(
        rows,
        period_end=selected_month,
        subject_code=selected_code,
        subject_label=selected_name,
        missing_message=(
            f"Sin dato publicado para {_markdown_text(selected_name)} "
            f"en {format_month_es(selected_month)}."
        ),
    )


def _today_in_mexico_city() -> date:
    return datetime.now(MEXICO_CITY_TZ).date()


def _latest_indicator_row(
    rows: Sequence[OfficialIndicator],
    indicator_code: str,
    *,
    today: date,
) -> OfficialIndicator | None:
    code_rows = [
        row
        for row in rows
        if row.indicator_code == indicator_code and row.period_end <= today
    ]
    with_value = [row for row in code_rows if row.indicator_value is not None]
    pool = with_value or code_rows
    return max(pool, key=lambda row: row.period_end, default=None)


def _banxico_value_text(indicator_code: str, value: Decimal | None) -> str:
    if value is None:
        return "Sin dato"
    if indicator_code in ("cetes_28d", "annual_inflation"):
        return format_percent(value)
    if indicator_code == "udi":
        return format_udi(value)
    return format(value, "f")


def _banxico_chart_values(
    indicator_code: str,
    value: Decimal | None,
) -> tuple[float | None, str | None]:
    if value is None:
        return None, None
    if indicator_code in ("cetes_28d", "annual_inflation"):
        return plotly_value(value), _plotly_text(format_percent(value))
    if indicator_code == "udi":
        return plotly_value(value), _plotly_text(format_udi(value))
    return plotly_value(value), _plotly_text(format(value, "f"))


def render_cetes_inflation_udi(rows: Sequence[OfficialIndicator]) -> None:
    """Render the Banxico CETES, annual inflation, and UDI view."""
    if not rows:
        st.caption(BANXICO_SOURCE_CAPTION)
        st.info(NO_OFFICIAL_ROWS_TEXT)
        return

    today = _today_in_mexico_city()
    columns = st.columns(3)
    for column, (indicator_code, label) in zip(columns, _BANXICO_TILES, strict=True):
        latest = _latest_indicator_row(rows, indicator_code, today=today)
        with column:
            if latest is None:
                st.metric(label, "Sin dato")
            else:
                value_text = _banxico_value_text(
                    indicator_code, latest.indicator_value
                )
                st.metric(label, value_text)
                st.caption(f"Al {format_date_es(latest.period_end)}")

    labels_by_code = dict(_BANXICO_TILES)
    options = tuple(label for _, label in _BANXICO_TILES)
    label_to_code = {label: code for code, label in _BANXICO_TILES}
    selected_label = st.selectbox("Indicador", options=options)
    selected_code = label_to_code[selected_label]
    chart_rows = sorted(
        (row for row in rows if row.indicator_code == selected_code),
        key=lambda row: row.period_end,
    )
    x_labels = [format_date_es(row.period_end) for row in chart_rows]
    pairs = [
        _banxico_chart_values(selected_code, row.indicator_value) for row in chart_rows
    ]
    y_values = [pair[0] for pair in pairs]
    hover_values = [pair[1] for pair in pairs]
    fig = _line_chart(
        x_labels,
        y_values,
        hover_values,
        tick_suffix="%" if selected_code != "udi" else "",
        yaxis_title="Pesos por UDI" if selected_code == "udi" else None,
    )
    fig.update_traces(mode="lines")
    st.plotly_chart(fig)

    st.caption(BANXICO_SOURCE_CAPTION)
    latest = _latest_indicator_row(rows, selected_code, today=today)
    selected_name = labels_by_code.get(selected_code, selected_code)
    _render_source_expander(
        rows,
        period_end=latest.period_end if latest is not None else None,
        subject_code=latest.subject_code if latest is not None else None,
        subject_label=latest.subject_label if latest is not None else None,
        indicator_code=selected_code,
        missing_message=f"Sin dato publicado para {selected_name}.",
    )
