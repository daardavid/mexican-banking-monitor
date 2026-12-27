"""CLI and backtest tests for saver alerts over CSV exports."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.analytics.saver_backtest import load_known_closures, run_saver_backtest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPOSITORY_ROOT / "config"
runner = CliRunner()

_INDICATOR_FIELDS = (
    "official_indicator_value_id",
    "indicator_code",
    "subject_code",
    "subject_label",
    "period_end",
    "revision",
    "indicator_value",
    "unit_code",
    "verification_status",
    "status_reason",
    "category",
    "sources",
    "loaded_at",
    "published_at",
)

_METRIC_FIELDS = (
    "metric_code",
    "institution_code",
    "period_end",
    "metric_observation_id",
    "metric_definition_version",
    "metric_label",
    "methodology_description",
    "institution_label",
    "reporting_scope_code",
    "reporting_scope_label",
    "metric_value",
    "output_unit_code",
    "display_format",
    "display_decimal_places",
    "comparability",
    "inputs",
    "calculated_at",
    "published_at",
)


def _indicator_row(
    row_id: int,
    indicator_code: str,
    subject_code: str,
    subject_label: str,
    period_end: str,
    value: str,
    *,
    category: str = "",
    source_file: str = "ICAP_SOFIPOS_202401.pdf",
    status: str = "verified",
    reason: str = "",
) -> dict[str, str]:
    return {
        "official_indicator_value_id": str(row_id),
        "indicator_code": indicator_code,
        "subject_code": subject_code,
        "subject_label": subject_label,
        "period_end": period_end,
        "revision": "1",
        "indicator_value": value,
        "unit_code": "percent",
        "verification_status": status,
        "status_reason": reason,
        "category": category,
        "sources": json.dumps(
            [{"file_name": source_file, "sha256": "a" * 64, "locator": str(row_id)}]
        ),
        "loaded_at": "2026-12-26 18:57:51-06",
        "published_at": "2026-12-26 18:57:53-06",
    }


def _metric_row(
    observation_id: int,
    institution_code: str,
    institution_label: str,
    period_end: str,
    value: str,
    *,
    base_low: bool = False,
) -> dict[str, str]:
    amount = "10000000" if base_low else "200000000"
    inputs = [
        {
            "role": "stage_3",
            "value": amount,
            "unit_code": "MXN",
            "source_locator": {"member": "sh_datos_40.csv"},
            "source_url": "https://example.test/sh_datos_csv_40.zip",
        },
        {
            "role": "stages_1_2",
            "value": amount,
            "unit_code": "MXN",
            "source_locator": {"member": "sh_datos_40.csv"},
            "source_url": "https://example.test/sh_datos_csv_40.zip",
        },
    ]
    return {
        "metric_code": "delinquency_ratio",
        "institution_code": institution_code,
        "period_end": period_end,
        "metric_observation_id": str(observation_id),
        "metric_definition_version": "1",
        "metric_label": "Delinquency ratio",
        "methodology_description": "IMOR de prueba.",
        "institution_label": institution_label,
        "reporting_scope_code": "individual_legal_entity",
        "reporting_scope_label": "Individual legal entity",
        "metric_value": value,
        "output_unit_code": "ratio",
        "display_format": "percent",
        "display_decimal_places": "2",
        "comparability": "EXACT",
        "inputs": json.dumps(inputs),
        "calculated_at": "2026-12-26 18:57:51-06",
        "published_at": "2026-12-26 18:57:53-06",
    }


def _write_csv(path: Path, fields: tuple[str, ...], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fields))
        writer.writeheader()
        writer.writerows(rows)


def _write_inputs(root: Path) -> tuple[Path, Path]:
    indicators = root / "indicators.csv"
    metrics = root / "metrics.csv"
    indicator_rows: list[dict[str, str]] = []
    row_id = 1
    for period, value in (
        ("2024-01-31", "13.0"),
        ("2024-02-29", "10.4"),
        ("2024-03-31", "11.8"),
        ("2024-07-31", "10.4"),
    ):
        indicator_rows.append(
            _indicator_row(
                row_id,
                "bank_icap",
                "bank_a",
                "Banco A",
                period,
                value,
                source_file="ICAP_BM_202401.pdf",
            )
        )
        row_id += 1
    indicator_rows.extend(
        [
            _indicator_row(
                row_id,
                "sofipo_nicap",
                "027001",
                "SOFIPO Uno",
                "2024-01-31",
                "120",
                category="1",
            ),
            _indicator_row(
                row_id + 1,
                "sofipo_nicap",
                "027001",
                "SOFIPO Uno",
                "2024-02-29",
                "",
                category="0",
                status="not_available",
                reason="requirement=0",
            ),
            _indicator_row(
                row_id + 2,
                "sofipo_nicap",
                "027001",
                "SOFIPO Uno",
                "2024-03-31",
                "110",
                category="2",
            ),
            _indicator_row(
                row_id + 3,
                "sofipo_nicap",
                "027001",
                "SOFIPO Uno",
                "2024-04-30",
                "130",
                category="1",
                status="not_verified",
                reason="nicap_row_check_failed",
            ),
        ]
    )
    with indicators.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=_INDICATOR_FIELDS)
        writer.writeheader()
        writer.writerows(indicator_rows)
    metric_rows = [
        _metric_row(1, "bank_a", "Banco A", "2024-01-31", "0.02"),
        _metric_row(2, "bank_a", "Banco A", "2024-02-29", "0.021"),
        _metric_row(3, "bank_h", "Banco Oculto", "2024-07-31", "0.5", base_low=True),
    ]
    with metrics.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=_METRIC_FIELDS)
        writer.writeheader()
        writer.writerows(metric_rows)
    return indicators, metrics


def test_backtest_saver_alerts_cli_writes_alerts_and_spanish_report(
    tmp_path: Path,
) -> None:
    indicators, metrics = _write_inputs(tmp_path)
    output = tmp_path / "out"
    result = runner.invoke(
        cli.app,
        [
            "backtest-saver-alerts",
            "--indicators",
            str(indicators),
            "--metrics",
            str(metrics),
            "--output",
            str(output),
            "--config-dir",
            str(CONFIG_DIR),
        ],
    )
    assert result.exit_code == 0, result.output
    alerts_path = output / "alerts.csv"
    report_path = output / "report.md"
    assert alerts_path.is_file()
    assert report_path.is_file()
    with alerts_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    icap_rows = [row for row in rows if row["alert_kind"] == "icap_below_minimum"]
    assert len(icap_rows) == 2
    february = next(row for row in icap_rows if row["period_end"] == "2024-02-29")
    assert february["reversal_3m"] == "se revirtió en 3 meses"
    july = next(row for row in icap_rows if row["period_end"] == "2024-07-31")
    assert july["reversal_3m"] == "sin tiempo para saber"
    assert july["previous_period"] == "2024-03-31"
    assert february["text"].startswith("Banco A: su ICAP bajó")
    assert (
        "El ICAP mide cuánto capital propio tiene el banco frente al riesgo de lo que "
        "presta e invierte. Quedó por debajo de la referencia general de 10.5%; a los "
        "bancos más grandes se les pide más."
    ) in february["text"]
    assert "Este aviso sale" not in february["text"]
    assert "nivel candidato" not in february["text"]
    assert february["text"].endswith("Fuente: CNBV ICAP_BM_202401.pdf.")
    category_rows = [row for row in rows if row["alert_kind"] == "nicap_category_drop"]
    assert len(category_rows) == 1
    assert category_rows[0]["period_end"] == "2024-03-31"
    assert category_rows[0]["reversal_3m"] == "se revirtió en 3 meses"
    summary_rows = [row for row in rows if row["alert_kind"] == "monthly_summary"]
    assert summary_rows
    assert all(row["reversal_3m"] == "no aplica" for row in summary_rows)

    report = report_path.read_text(encoding="utf-8")
    lines = report.splitlines()
    assert lines[0] == "# Retrospectiva de alertas para ahorradores"
    assert lines[1] == "## Resumen en español sencillo"
    summary = lines[2 : lines.index("")]
    assert len(summary) == 10
    assert all(line.startswith("- **") for line in summary)
    assert any("Avisos por mes" in line for line in summary)
    assert any("3 instituciones" in line for line in summary)
    rate_line = next(line for line in summary if "3 instituciones" in line)
    assert "avisos si las 3 fueran SOFIPOs" in rate_line
    assert "si las 3 fueran bancos" in rate_line
    assert "con el promedio de todas" in rate_line
    assert any("posible ruido" in line for line in summary)
    assert any("CAME" in line for line in summary)
    assert any("Qué debes decidir" in line for line in summary)
    assert "las tablas públicas no dicen cuándo se hizo público cada valor" in report
    assert "Sección CAME" in report
    assert "todas con fecha impresa o, en dos casos, inferida (enero y diciembre de 2024)" in report
    assert "comprobada" not in report
    assert "2024-10-08" in report
    assert "2025-04-23" in report
    assert "51 días" in report
    caveat = (
        "La CNBV modificó sus tablas de diciembre de 2023 a abril de 2025 el 6 de noviembre de 2025"
    )
    assert caveat in report
    assert report.count(caveat) == 1
    assert "se revirtió en 3 meses" in report
    assert "sin tiempo para saber" in report
    assert "institución que después cerró" in report
    assert "sin cierre documentado (posible ruido)" in report
    assert "Otros cierres" in report or "otros cierres" in report
    assert "SOFIPO sin dato de capital" in report
    assert "reader_problem_status" in report
    assert "Subida mínima de IMOR" in report
    assert "0.25" in report and "1.0" in report
    assert "Nivel ICAP" in report
    assert "| 10.5% |" in report
    assert "| 11% |" in report
    assert "| 12% |" in report
    assert "| 13% |" in report
    assert "Notas de ICAP en el resumen mensual" in report
    assert (
        "| Está por debajo de 12%, cerca de la referencia general de 10.5%. | 1 | 1 |"
    ) in report
    assert "| Está por debajo de la referencia general de 10.5%. | 2 | 1 |" in report
    assert "3 instituciones" in report
    assert "category_0_undefined" in report
    assert "hidden_low_base" in report
    assert "posible ruido" in report
    assert "no dicen que una institución sea segura o vaya a fallar" in report
    for row in rows:
        lowered = row["text"].lower()
        assert "segura" not in lowered
        assert "fall" not in lowered
        assert "Si tú tienes dinero en" not in row["text"]
        assert "nivel candidato" not in row["text"]
    for kind in ("nicap_category_drop", "icap_below_minimum", "unusual_delinquency_rise"):
        for row in rows:
            if row["alert_kind"] == kind:
                assert "Es un dato para revisar: por sí solo no dice qué va a pasar." in row["text"]
                assert "Fuente: " in row["text"]


def test_known_closures_config_documents_only_the_qa_file() -> None:
    closures = load_known_closures(CONFIG_DIR / "known_closures.csv")
    assert [(c.subject_code, c.date_text) for c in closures] == [
        ("027038", "2025-06-13"),
        ("027016", "2025-01-15"),
        ("027028", "2026-09"),
    ]
    by_code = {c.subject_code: c for c in closures}
    assert by_code["027038"].name == "Consejo de Asistencia al Microemprendedor (CAME)"
    assert by_code["027016"].name == "Financiera Auxi"
    assert by_code["027028"].name == "Acción y Evolución"
    assert all(c.source_url.startswith("https://") for c in closures)


def test_backtest_reversal_window_includes_month_3_and_excludes_month_4(
    tmp_path: Path,
) -> None:
    indicators = tmp_path / "indicators.csv"
    metrics = tmp_path / "metrics.csv"
    rows = [
        _indicator_row(1, "bank_icap", "bank_three", "Banco Tres", "2023-12-31", "13.0"),
        _indicator_row(2, "bank_icap", "bank_three", "Banco Tres", "2024-01-31", "10.4"),
        _indicator_row(3, "bank_icap", "bank_three", "Banco Tres", "2024-04-30", "13.0"),
        _indicator_row(4, "bank_icap", "bank_four", "Banco Cuatro", "2023-12-31", "13.0"),
        _indicator_row(5, "bank_icap", "bank_four", "Banco Cuatro", "2024-01-31", "10.4"),
        _indicator_row(6, "bank_icap", "bank_four", "Banco Cuatro", "2024-05-31", "13.0"),
    ]
    _write_csv(indicators, _INDICATOR_FIELDS, rows)
    _write_csv(metrics, _METRIC_FIELDS, [])
    output = tmp_path / "out"
    run_saver_backtest(
        indicators_path=indicators,
        metrics_path=metrics,
        output_dir=output,
        config_dir=CONFIG_DIR,
    )
    with (output / "alerts.csv").open(encoding="utf-8", newline="") as handle:
        alerts = list(csv.DictReader(handle))
    icap = {
        row["subject_code"]: row["reversal_3m"]
        for row in alerts
        if row["alert_kind"] == "icap_below_minimum"
    }
    assert icap == {
        "bank_three": "se revirtió en 3 meses",
        "bank_four": "no se revirtió en 3 meses",
    }


def test_backtest_closure_before_alert_does_not_count_as_closed(tmp_path: Path) -> None:
    indicators = tmp_path / "indicators.csv"
    metrics = tmp_path / "metrics.csv"
    rows = [
        _indicator_row(1, "sofipo_nicap", "027038", "CAME", "2025-05-31", "120", category="1"),
        _indicator_row(2, "sofipo_nicap", "027038", "CAME", "2025-07-31", "110", category="2"),
        _indicator_row(3, "sofipo_nicap", "027038", "CAME", "2025-08-31", "120", category="1"),
        _indicator_row(4, "sofipo_nicap", "027038", "CAME", "2025-10-31", "120", category="1"),
    ]
    _write_csv(indicators, _INDICATOR_FIELDS, rows)
    _write_csv(metrics, _METRIC_FIELDS, [])
    output = tmp_path / "out"
    run_saver_backtest(
        indicators_path=indicators,
        metrics_path=metrics,
        output_dir=output,
        config_dir=CONFIG_DIR,
    )
    report = (output / "report.md").read_text(encoding="utf-8")
    assert "| Caída de categoría NICAP | 0 | 1 |" in report
    assert "Sin avisos antes del cierre." in report


def test_backtest_missing_data_caveat_counts_only_alerts_in_range(tmp_path: Path) -> None:
    indicators = tmp_path / "indicators.csv"
    metrics = tmp_path / "metrics.csv"
    months = (
        "2023-11-30",
        "2023-12-31",
        "2024-01-31",
        "2025-04-30",
        "2025-05-31",
    )
    rows: list[dict[str, str]] = []
    row_id = 1
    for subject_code, label in (("027002", "Dos"), ("027003", "Tres")):
        for month in months:
            rows.append(
                _indicator_row(
                    row_id,
                    "sofipo_nicap",
                    subject_code,
                    label,
                    month,
                    "120",
                    category="1",
                )
            )
            row_id += 1
    for month in months:
        if month in ("2023-12-31", "2025-05-31"):
            rows.append(
                _indicator_row(
                    row_id,
                    "sofipo_nicap",
                    "027001",
                    "Uno",
                    month,
                    "",
                    category="",
                    status="not_available",
                    reason="nicap=n.d.",
                )
            )
        else:
            rows.append(
                _indicator_row(
                    row_id,
                    "sofipo_nicap",
                    "027001",
                    "Uno",
                    month,
                    "120",
                    category="1",
                )
            )
        row_id += 1
    _write_csv(indicators, _INDICATOR_FIELDS, rows)
    _write_csv(metrics, _METRIC_FIELDS, [])
    output = tmp_path / "out"
    run_saver_backtest(
        indicators_path=indicators,
        metrics_path=metrics,
        output_dir=output,
        config_dir=CONFIG_DIR,
    )
    report = (output / "report.md").read_text(encoding="utf-8")
    assert "Afecta a **1** aviso" in report
    assert "Afecta a **2** avisos" not in report


def test_backtest_saver_alerts_cli_reports_missing_file(tmp_path: Path) -> None:
    result = runner.invoke(
        cli.app,
        [
            "backtest-saver-alerts",
            "--indicators",
            str(tmp_path / "missing.csv"),
            "--metrics",
            str(tmp_path / "missing-metrics.csv"),
            "--output",
            str(tmp_path / "out"),
            "--config-dir",
            str(CONFIG_DIR),
        ],
    )
    assert result.exit_code == 1
    assert "saver alerts backtest failed" in result.output
    assert "file not found" in result.output
