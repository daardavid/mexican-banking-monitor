from __future__ import annotations

import csv
import io
import json
import platform
import re
import sys
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Annotated, NoReturn

import httpx
import psycopg
import typer
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr

from mx_bank_monitor import __version__
from mx_bank_monitor.analytics.saver_backtest import (
    SaverBacktestError,
    run_saver_backtest,
)
from mx_bank_monitor.config import (
    ConfigValidationError,
    load_config_bundle,
    load_savings_rates_document,
)
from mx_bank_monitor.config.models import ConfigBundle, DefinitionLifecycle
from mx_bank_monitor.domain.savings_backup import decide_backup, parse_commits
from mx_bank_monitor.domain.savings_rate_drops import (
    compare_savings_rate_drops,
    drops_to_dict,
    load_json_file,
    load_previous_state_for_drops,
    parse_drops_snapshot,
    parse_reading_snapshot,
    readings_from_previous_state,
    readings_from_rates_payload,
    render_drop_report_markdown,
)
from mx_bank_monitor.domain.savings_rates import (
    FetchedPage,
    PageFailure,
    SavingsReasonCode,
    SavingsState,
    inspect_product_context,
    mexico_city_date,
    resolve_discover_link,
)
from mx_bank_monitor.ingestion.artifacts import (
    ArtifactStore,
    LocalArtifactStore,
    SupabaseArtifactStore,
)
from mx_bank_monitor.ingestion.banxico_cards import (
    CardsError,
    build_cards_file,
    extract_cards_pdf,
    validate_cards_folder,
    write_cards_csv,
)
from mx_bank_monitor.ingestion.banxico_cards_download import (
    MAX_CARD_PDF_BYTES,
    CardsDownloadError,
    download_banxico_cards,
)
from mx_bank_monitor.ingestion.banxico_sie import (
    ANNUAL_INFLATION_CODE,
    SIE_TIMEOUT_SECONDS,
    SieError,
    SieResponse,
    annual_inflation,
    fetch_sie,
    parse_sie_response,
    sie_url,
)
from mx_bank_monitor.ingestion.cnbv_capital import (
    CapitalMonth,
    CapitalTable,
    CapitalTableError,
    isolate_capital_conflicts,
    parse_capital_bulletin,
    parse_capital_pdf,
    reconcile_capital,
)
from mx_bank_monitor.ingestion.cnbv_period_window import period_window
from mx_bank_monitor.ingestion.cnbv_portfolio import CnbvPortfolioAdapter, cnbv_ssl_context
from mx_bank_monitor.ingestion.cnbv_sofipo import (
    SofipoCapitalResult,
    SofipoSeriesResult,
    SofipoSourceError,
    comparable_company_name,
    iter_capital_rows,
    iter_series_rows,
    parse_sofipo_capital,
    parse_sofipo_series,
    write_capital_csv,
    write_series_csv,
)
from mx_bank_monitor.ingestion.discovery import DiscoveryError
from mx_bank_monitor.ingestion.health_files import (
    DEFAULT_MONTHS,
    HealthFilesError,
    download_health_files,
)
from mx_bank_monitor.ingestion.http import HttpArtifactClient
from mx_bank_monitor.ingestion.public_data import (
    PublicDataError,
    apply_public_cards_update,
    build_banxico_payload,
    build_public_cards_payload,
    build_public_rates_payload,
    check_banxico_file,
    check_cards_file,
    check_tasas_file,
    write_payload_atomic,
)
from mx_bank_monitor.ingestion.public_health import check_health_file
from mx_bank_monitor.ingestion.savings_rates import (
    PoliteHttpReader,
    SavedPagesReader,
    SavingsRatesError,
    fetch_savings_rates_pages,
    format_report,
    load_state_file,
    reading_json,
    run_savings_rates,
    state_json,
)
from mx_bank_monitor.persistence.backfill import (
    BackfillPeriodReport,
    newest_source_period,
    run_backfill,
)
from mx_bank_monitor.persistence.backfill_report import (
    BackfillReportError,
    build_backfill_report,
    render_backfill_report_markdown,
)
from mx_bank_monitor.persistence.definitions import (
    DefinitionPublishError,
    canonical_json,
    publish_definitions,
)
from mx_bank_monitor.persistence.metric_runs import MetricRunError, calculate_metric
from mx_bank_monitor.persistence.official_indicators import (
    IndicatorRecord,
    OfficialIndicatorsError,
    bank_capital_records,
    banxico_records,
    load_official_indicators,
    publish_official_indicators,
    sofipo_capital_records,
    sofipo_series_records,
)
from mx_bank_monitor.persistence.postgres import DatabasePreflightError, PostgresRepository
from mx_bank_monitor.persistence.public_health import (
    PublicHealthPersistenceError,
    export_public_health,
)
from mx_bank_monitor.persistence.public_metrics import PublicMetricsError, publish_bank_metrics
from mx_bank_monitor.persistence.quality_issues import (
    QualityIssueError,
    flag_fact,
    list_open_issues,
    resolve_issue,
)
from mx_bank_monitor.persistence.regulatory_slice import (
    RegulatorySliceError,
    ingest_regulatory_slice,
    record_human_decision,
)
from mx_bank_monitor.persistence.undo_load import (
    LoadSelection,
    LoadSummary,
    UndoLoadError,
    UndoReport,
    inspect_load,
    undo_load,
)
from mx_bank_monitor.provenance import ProvenanceError, resolve_git_sha
from mx_bank_monitor.settings import Settings, get_settings

app = typer.Typer(
    no_args_is_help=True,
    help="Mexico Banking Monitor command line.",
    # Local variables can hold the connection string.
    pretty_exceptions_show_locals=False,
)


@app.command()
def doctor(check_database: bool = typer.Option(False, "--database")) -> None:
    """Check whether a laptop is ready to work on the project."""
    settings = get_settings()
    typer.echo(f"mx-bank-monitor: {__version__}")
    typer.echo(f"python: {platform.python_version()}")
    typer.echo(f"environment: {settings.env}")
    typer.echo(f"database configured: {'yes' if settings.database_configured else 'no'}")

    if check_database:
        if not settings.database_configured or settings.database_url is None:
            raise typer.BadParameter("MBM_DATABASE_URL is not configured")

        repository = PostgresRepository(settings.database_url)
        try:
            if not repository.ping():
                raise DatabasePreflightError("Database ping returned an unexpected response.")
            typer.echo("database reachable: yes")
            repository.preflight_schema()
            typer.echo("database schema: expected legacy objects present")
        except DatabasePreflightError as error:
            typer.echo(f"database preflight failed: {error}", err=True)
            raise typer.Exit(code=1) from None


@app.command("validate-config")
def validate_config(config_dir: Path = Path("config")) -> None:
    """Validate the complete version-controlled editorial configuration bundle."""
    savings_path = config_dir / "savings_rates.yml"
    try:
        bundle = load_config_bundle(config_dir)
        savings = (
            load_savings_rates_document(savings_path) if savings_path.is_file() else None
        )
    except ConfigValidationError as error:
        typer.echo(f"config validation failed: {error}", err=True)
        raise typer.Exit(code=1) from None

    savings_count = (
        f" savings_products={len(savings.products)}" if savings is not None else ""
    )
    typer.echo(
        "config valid: "
        f"schema_version={bundle.schema_version} "
        f"sources={len(bundle.sources.sources)} "
        f"institutions={len(bundle.institutions.institutions)} "
        f"reporting_scopes={len(bundle.reporting_scopes.reporting_scopes)} "
        f"concepts={len(bundle.concepts.concepts)} "
        f"regulatory_concepts={len(bundle.mappings.regulatory_concepts)} "
        f"mappings={len(bundle.mappings.mappings)} "
        f"metrics={len(bundle.metrics.metrics)} "
        f"percentiles={len(bundle.analytics.percentiles)} "
        f"rankings={len(bundle.analytics.rankings)} "
        f"drivers={len(bundle.analytics.drivers)} "
        f"alerts={len(bundle.analytics.alerts)} "
        f"saver_rules={len(bundle.saver_alerts.rules)}"
        f"{savings_count}"
    )


@app.command("backtest-saver-alerts")
def backtest_saver_alerts(
    indicators: Annotated[
        Path, typer.Option("--indicators", help="CSV export of public official indicators.")
    ],
    metrics: Annotated[
        Path, typer.Option("--metrics", help="CSV export of public bank metrics.")
    ],
    output: Annotated[
        Path, typer.Option("--output", help="Directory for alerts.csv and report.md.")
    ],
    public_dates: Annotated[
        Path | None,
        typer.Option(
            "--public-dates", help="CSV with CAME first public dates (printed or inferred)."
        ),
    ] = None,
    config_dir: Annotated[
        Path, typer.Option("--config-dir", help="Editorial configuration directory.")
    ] = Path("config"),
) -> None:
    """Backtest the savers alert rules from CSV exports and write a Spanish report."""
    try:
        result = run_saver_backtest(
            indicators_path=indicators,
            metrics_path=metrics,
            output_dir=output,
            config_dir=config_dir,
            public_dates_path=public_dates,
        )
    except (ConfigValidationError, SaverBacktestError) as error:
        typer.echo(f"saver alerts backtest failed: {error}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(
        "saver alerts backtest written: "
        f"alerts={result.total_alerts} warning_alerts={result.warning_alerts} "
        f"alerts_csv={result.alerts_path} report={result.report_path}"
    )


class StoreChoice(StrEnum):
    LOCAL = "local"
    SUPABASE = "supabase"


class HumanDecision(StrEnum):
    ACCEPT = "ACCEPT"
    REJECT = "REJECT"
    REVOKE = "REVOKE"


class FlagSeverity(StrEnum):
    BLOCKER = "BLOCKER"
    REVIEW = "REVIEW"


_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CLI_MONTH_RE = re.compile(r"^[0-9]{4}-[0-9]{2}$")


def _parse_cli_month(raw: str, option: str) -> str:
    if _CLI_MONTH_RE.fullmatch(raw) is None:
        raise typer.BadParameter(f"{option} must use YYYY-MM format")
    return raw.replace("-", "")


def _validate_backfill_window(source: str, from_period: str, to_period: str) -> tuple[str, ...]:
    if source != "cnbv_portfolio":
        raise typer.BadParameter("only cnbv_portfolio is supported")
    first = _parse_cli_month(from_period, "--from")
    last = _parse_cli_month(to_period, "--to")
    try:
        return period_window(first, last)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None


def _require_database(settings: Settings) -> SecretStr:
    if not settings.database_configured or settings.database_url is None:
        raise typer.BadParameter("MBM_DATABASE_URL is not configured")
    return settings.database_url


def _load_reviewed_bundle(config_dir: Path) -> tuple[ConfigBundle, str]:
    try:
        return load_config_bundle(config_dir), resolve_git_sha(config_dir)
    except (ConfigValidationError, ProvenanceError) as error:
        _fail("reviewed configuration unavailable", error)


def _fail(label: str, error: Exception) -> NoReturn:
    typer.echo(f"{label}: {error}", err=True)
    raise typer.Exit(code=1) from None


def _artifact_store(
    choice: StoreChoice, settings: Settings, database_url: SecretStr
) -> ArtifactStore:
    if choice is StoreChoice.SUPABASE:
        if not settings.supabase_url or not settings.supabase_secret_key:
            raise typer.BadParameter("Supabase Storage credentials are not configured")
        return SupabaseArtifactStore(
            supabase_url=settings.supabase_url, secret_key=settings.supabase_secret_key
        )
    # A shared database must never point at evidence that exists on one laptop only.
    try:
        target = conninfo_to_dict(database_url.get_secret_value())
    except psycopg.Error:
        raise typer.BadParameter("MBM_DATABASE_URL is not a valid connection string") from None
    host = target.get("host")
    if host not in _LOCAL_HOSTS or target.get("hostaddr", host) not in _LOCAL_HOSTS:
        raise typer.BadParameter("the local artifact store requires a local database")
    return LocalArtifactStore()


@app.command("publish-definitions")
def publish_definitions_command(config_dir: Path = Path("config")) -> None:
    """Publish the reviewed YAML definitions as immutable database versions."""
    database_url = _require_database(get_settings())
    bundle, git_sha = _load_reviewed_bundle(config_dir)
    try:
        with PostgresRepository(database_url).connection() as connection:
            report = publish_definitions(connection, bundle, git_sha=git_sha)
    except (DatabasePreflightError, DefinitionPublishError) as error:
        _fail("definition publishing failed", error)
    typer.echo(f"definitions published: inserted={report.inserted} reused={report.reused}")


@app.command("ingest-cnbv-slice")
def ingest_cnbv_slice(
    store: Annotated[
        StoreChoice, typer.Option(help="Where the exact source files are kept.")
    ],
    config_dir: Path = Path("config"),
) -> None:
    """Observe the CNBV package once and persist the reviewed three-period slice."""
    settings = get_settings()
    database_url = _require_database(settings)
    bundle, git_sha = _load_reviewed_bundle(config_dir)
    source = next(item for item in bundle.sources.sources if item.code == "cnbv_portfolio")
    artifact_store = _artifact_store(store, settings, database_url)
    with HttpArtifactClient(verify=cnbv_ssl_context()) as client:
        outcome = CnbvPortfolioAdapter(source, clock=lambda: datetime.now(UTC)).observe(client)
    try:
        with PostgresRepository(database_url).connection() as connection:
            report = ingest_regulatory_slice(
                connection, outcome, artifact_store, source=source, git_sha=git_sha
            )
    except (DatabasePreflightError, RegulatorySliceError) as error:
        _fail("slice ingestion failed", error)
    typer.echo(
        f"slice ingestion {report.status}: run={report.ingestion_run_id} "
        f"release={report.release_identity_hash} inserted={report.facts_inserted} "
        f"accepted={report.facts_accepted} pending={report.facts_pending} "
        f"unchanged={report.facts_unchanged}"
    )


def _print_backfill_period(item: BackfillPeriodReport) -> None:
    extras = f" missing={item.missing_count}" if item.missing_count else ""
    if item.error_code is not None:
        extras += f" error={item.error_code}"
    if item.unregistered:
        extras += f" unregistered={','.join(item.unregistered)}"
    typer.echo(
        f"period {item.period} {item.status}: run={item.ingestion_run_id} "
        f"rows={item.row_count} sha256={item.rows_sha256[:12]} "
        f"inserted={item.facts_inserted} accepted={item.facts_accepted} "
        f"pending={item.facts_pending} unchanged={item.facts_unchanged}{extras}"
    )


_CAPITAL_CSV_HEADER = (
    "period",
    "institution_code",
    "bank_label",
    "ccf",
    "ccb",
    "icap",
    "category",
    "status",
    "files",
    "sha256",
    "locators",
)


def _capital_input_files(directory: Path) -> list[Path]:
    selected = [
        path
        for path in directory.iterdir()
        if path.is_file()
        and (
            (path.name.startswith("ICAP_BM_") and path.name.endswith(".pdf"))
            or (path.name.startswith("BE_BM_") and path.name.endswith(".xlsx"))
        )
    ]
    return sorted(selected, key=lambda path: path.name)


def _write_capital_csv(path: Path, months: tuple[CapitalMonth, ...]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(_CAPITAL_CSV_HEADER)
        for month in months:
            if month.status == "conflict":
                continue
            for row in month.rows:
                writer.writerow(
                    [
                        month.period,
                        row.bank_code,
                        row.bank_label,
                        str(row.ccf),
                        str(row.ccb),
                        str(row.icap),
                        row.category or "",
                        month.status,
                        ";".join(row.files),
                        ";".join(row.sha256s),
                        ";".join(row.locators),
                    ]
                )


def _read_capital_months(
    files: Path, *, isolate_conflicts: bool = False
) -> tuple[tuple[CapitalMonth, ...], bool]:
    tables: list[CapitalTable] = []
    fatal = False
    for path in _capital_input_files(files):
        content = path.read_bytes()
        try:
            if path.name.endswith(".pdf"):
                table = parse_capital_pdf(content, path.name)
            else:
                table = parse_capital_bulletin(content, path.name)
        except CapitalTableError as error:
            if error.code == "table_not_readable":
                typer.echo(f"unreadable {path.name}: {error.code} - {error.message}")
            else:
                typer.echo(
                    f"error {path.name}: {error.code} - {error.message}", err=True
                )
                fatal = True
            continue
        except Exception as error:
            typer.echo(f"error {path.name}: unexpected - {error}", err=True)
            fatal = True
            continue
        tables.append(table)
    months = reconcile_capital(tables)
    if isolate_conflicts:
        months = isolate_capital_conflicts(tables, months)
    for month in months:
        typer.echo(f"period {month.period} {month.status} banks={len(month.rows)}")
        for difference in month.differences:
            typer.echo(f"  difference: {difference}")
        for row in month.disputed:
            typer.echo(f"  left without a value: {row.bank_code}")
    return months, fatal


@app.command("read-cnbv-capital")
def read_cnbv_capital(
    files: Annotated[
        Path,
        typer.Option("--files", help="Folder with ICAP_BM_*.pdf and BE_BM_*.xlsx files."),
    ],
    output: Annotated[
        Path,
        typer.Option("--output", help="UTF-8 CSV output file."),
    ],
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite an existing CSV output file."),
    ] = False,
) -> None:
    """Read CNBV capital PDFs and bulletins and write verified rows to CSV."""
    if not files.is_dir():
        typer.echo(f"capital folder not found: {files}", err=True)
        raise typer.Exit(code=1)
    if output.exists() and not force:
        typer.echo(f"output file exists (use --force to overwrite): {output}", err=True)
        raise typer.Exit(code=1)
    months, fatal = _read_capital_months(files)
    try:
        _write_capital_csv(output, months)
    except OSError as error:
        typer.echo(f"could not write output CSV: {error}", err=True)
        raise typer.Exit(code=1) from None
    conflict = any(month.status == "conflict" for month in months)
    if fatal or conflict:
        raise typer.Exit(code=1)


@app.command("read-banxico-cards")
def read_banxico_cards(
    files: Annotated[
        Path,
        typer.Option("--files", help="Folder with Banxico credit card comparison PDFs."),
    ],
    output: Annotated[
        Path,
        typer.Option("--output", help="UTF-8 CSV output file."),
    ],
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite an existing CSV output file."),
    ] = False,
) -> None:
    """Read Banxico credit card comparison PDFs and write rows to CSV."""
    if not files.is_dir():
        typer.echo(f"cards folder not found: {files}", err=True)
        raise typer.Exit(code=1)
    if output.exists() and not force:
        typer.echo(f"output file exists (use --force to overwrite): {output}", err=True)
        raise typer.Exit(code=1)
    paths = sorted(
        {path for path in files.iterdir() if path.is_file() and path.suffix.lower() == ".pdf"},
        key=lambda path: path.name,
    )
    if not paths:
        typer.echo(f"error: folder has no PDF files: {files}", err=True)
        raise typer.Exit(code=1)
    parsed = []
    errors: list[tuple[str, str, str]] = []
    for path in paths:
        try:
            content = path.read_bytes()
            parsed.append(build_cards_file(extract_cards_pdf(content, path.name)))
        except CardsError as error:
            errors.append((path.name, error.code, error.message))
        except OSError as error:
            errors.append((path.name, "file_read_error", str(error)))
        except Exception as error:
            errors.append((path.name, "unexpected", str(error)))
    if errors:
        for filename, code, message in errors:
            typer.echo(f"error {filename}: {code} - {message}", err=True)
        raise typer.Exit(code=1)
    try:
        ordered = validate_cards_folder(parsed)
    except CardsError as error:
        typer.echo(f"error: {error.code} - {error.message}", err=True)
        raise typer.Exit(code=1) from None
    try:
        write_cards_csv(output, ordered)
    except OSError as error:
        typer.echo(f"could not write output CSV: {error}", err=True)
        raise typer.Exit(code=1) from None
    for item in ordered:
        typer.echo(
            f"group {item.card_group} month {item.data_month} "
            f"cards {len(item.rows)} sha256 {item.sha256}"
        )


@app.command("download-banxico-cards")
def download_banxico_cards_command(
    output: Annotated[
        Path,
        typer.Option("--output", help="Folder for the six Banxico card PDFs."),
    ],
) -> None:
    """Download the six Banxico credit card comparison PDFs."""
    try:
        with HttpArtifactClient(max_bytes=MAX_CARD_PDF_BYTES) as client:
            files = download_banxico_cards(output, client=client)
    except (CardsDownloadError, DiscoveryError, ValueError) as error:
        _fail("banxico cards download failed", error)
    typer.echo(f"banxico cards downloaded: output={output} files={len(files)}")


@app.command("backfill")
def backfill_command(
    source: Annotated[str, typer.Option("--source", help="Source code to backfill.")],
    from_period: Annotated[str, typer.Option("--from", help="First month in YYYY-MM format.")],
    to_period: Annotated[str, typer.Option("--to", help="Last month in YYYY-MM format.")],
    store: Annotated[
        StoreChoice, typer.Option(help="Where the exact source files are kept.")
    ],
    resume: Annotated[
        bool,
        typer.Option(
            "--resume/--no-resume",
            help="Skip months that already have a matching completed checkpoint.",
        ),
    ] = True,
    closed_months_only: Annotated[
        bool,
        typer.Option(
            "--closed-months-only",
            help="Refuse a window that includes the newest month of the source.",
        ),
    ] = False,
    config_dir: Path = Path("config"),
) -> None:
    """Observe the CNBV package once and backfill one audited run per month."""
    periods = _validate_backfill_window(source, from_period, to_period)

    settings = get_settings()
    database_url = _require_database(settings)
    bundle, git_sha = _load_reviewed_bundle(config_dir)
    source_def = next(item for item in bundle.sources.sources if item.code == source)
    artifact_store = _artifact_store(store, settings, database_url)
    with HttpArtifactClient(verify=cnbv_ssl_context()) as client:
        outcome = CnbvPortfolioAdapter(source_def, clock=lambda: datetime.now(UTC)).observe(
            client
        )
    try:
        with PostgresRepository(database_url).connection() as connection:
            report = run_backfill(
                connection,
                outcome,
                artifact_store,
                source=source_def,
                git_sha=git_sha,
                periods=periods,
                resume=resume,
                closed_months_only=closed_months_only,
                on_period=_print_backfill_period,
            )
    except (DatabasePreflightError, RegulatorySliceError) as error:
        _fail("backfill failed", error)

    typer.echo(
        f"backfill total: window_run={report.window_ingestion_run_id} "
        f"release={report.release_identity_hash} "
        f"succeeded={report.succeeded_count} no_change={report.no_change_count} "
        f"skipped={report.skipped_count} quarantined={report.quarantined_count} "
        f"inserted={report.facts_inserted} accepted={report.facts_accepted} "
        f"pending={report.facts_pending} unchanged={report.facts_unchanged}"
    )
    if report.quarantined_periods:
        raise typer.Exit(code=1)


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


@app.command("closed-months")
def closed_months_command(
    source: Annotated[str, typer.Option("--source", help="Source code to inspect.")],
    count: Annotated[
        int,
        typer.Option("--count", help="Number of months in the window."),
    ] = 13,
    config_dir: Path = Path("config"),
) -> None:
    """Print the newest closed month window for a source."""
    if source != "cnbv_portfolio":
        _fail("closed months failed", ValueError("only cnbv_portfolio is supported"))
    if count < 1 or count > 60:
        raise typer.BadParameter("--count must be between 1 and 60")
    try:
        bundle = load_config_bundle(config_dir)
    except ConfigValidationError as error:
        _fail("closed months failed", error)
    source_def = next((item for item in bundle.sources.sources if item.code == source), None)
    if source_def is None:
        _fail("closed months failed", ValueError(f"source {source} is not configured"))
    try:
        with HttpArtifactClient(verify=cnbv_ssl_context()) as client:
            outcome = CnbvPortfolioAdapter(source_def, clock=lambda: datetime.now(UTC)).observe(
                client
            )
    except DiscoveryError as error:
        _fail("closed months failed", error)
    if outcome.failure is not None:
        _fail("closed months failed", RuntimeError(outcome.failure.error_summary))
    if outcome.release is None:
        _fail(
            "closed months failed",
            RuntimeError("the source observation returned no release"),
        )
    try:
        newest = newest_source_period(outcome.release)
    except (DiscoveryError, ValueError) as error:
        _fail("closed months failed", error)

    closed_year, closed_month = _shift_month(newest.year, newest.month, -1)
    if (closed_year, closed_month) < (2022, 1):
        _fail(
            "closed months failed",
            ValueError("the newest source month has no closed month since 2022-01"),
        )
    start_year, start_month = _shift_month(closed_year, closed_month, -(count - 1))
    if (start_year, start_month) < (2022, 1):
        start_year, start_month = 2022, 1
    typer.echo(f"from_month={start_year:04d}-{start_month:02d}")
    typer.echo(f"to_month={closed_year:04d}-{closed_month:02d}")


@app.command("backfill-report")
def backfill_report_command(
    source: Annotated[str, typer.Option("--source", help="Source code to inspect.")],
    from_period: Annotated[str, typer.Option("--from", help="First month in YYYY-MM format.")],
    to_period: Annotated[str, typer.Option("--to", help="Last month in YYYY-MM format.")],
) -> None:
    """Print a read-only backfill quality report in Markdown."""
    periods = _validate_backfill_window(source, from_period, to_period)
    database_url = _require_database(get_settings())
    try:
        with PostgresRepository(database_url).connection() as connection:
            report = build_backfill_report(
                connection,
                source_code=source,
                periods=periods,
            )
    except (DatabasePreflightError, BackfillReportError) as error:
        _fail("backfill report failed", error)

    typer.echo(render_backfill_report_markdown(report))
    if not report.ready:
        raise typer.Exit(code=1)


@app.command("undo-load")
def undo_load_command(
    source: Annotated[str, typer.Option("--source", help="Source code of the load.")],
    git_sha: Annotated[
        str, typer.Option("--git-sha", help="Full git SHA recorded on the load runs.")
    ],
    since: Annotated[
        str,
        typer.Option("--since", help="First run start, ISO 8601 with offset (inclusive)."),
    ],
    until: Annotated[
        str,
        typer.Option("--until", help="End of window, ISO 8601 with offset (exclusive)."),
    ],
    execute: Annotated[
        bool,
        typer.Option(
            "--execute", help="Append the REVOKE decisions; without it nothing is written."
        ),
    ] = False,
    include_unfinished: Annotated[
        bool,
        typer.Option(
            "--include-unfinished",
            help="Accept runs that a killed process left as running. Check that it is dead first.",
        ),
    ] = False,
    expect_facts: Annotated[
        int | None,
        typer.Option("--expect-facts", help="Fact count printed by the dry run."),
    ] = None,
    expect_sha256: Annotated[
        str | None,
        typer.Option("--expect-sha256", help="Fact id hash printed by the dry run."),
    ] = None,
    actor: Annotated[
        str | None, typer.Option("--actor", help="Stable reviewer key for the REVOKE decisions.")
    ] = None,
    reason: Annotated[
        str | None, typer.Option("--reason", help="Reason recorded on every new decision.")
    ] = None,
    restore_reason: Annotated[
        str | None,
        typer.Option(
            "--restore-reason",
            help="Accept again the facts that --actor revoked with exactly this reason.",
        ),
    ] = None,
) -> None:
    """Inspect or undo one CNBV load by appending human REVOKE decisions."""
    since_value = _parse_iso_instant(since, "--since")
    until_value = _parse_iso_instant(until, "--until")
    try:
        selection = LoadSelection(
            source_code=source,
            git_sha=git_sha,
            since=since_value,
            until=until_value,
            include_unfinished=include_unfinished,
        )
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None
    if execute and (
        expect_facts is None or expect_sha256 is None or actor is None or reason is None
    ):
        raise typer.BadParameter(
            "--execute requires --expect-facts, --expect-sha256, --actor, and --reason"
        )
    if restore_reason is not None and not execute:
        raise typer.BadParameter("--restore-reason needs --execute; run the dry run without it")

    database_url = _require_database(get_settings())
    if not execute:
        try:
            with PostgresRepository(database_url).connection() as connection:
                summary = inspect_load(connection, selection)
        except (DatabasePreflightError, UndoLoadError) as error:
            _fail("undo load failed", error)
        _print_load_summary(summary)
        typer.echo("dry run: nothing was changed.")
        return

    assert expect_facts is not None
    assert expect_sha256 is not None
    assert actor is not None
    assert reason is not None
    try:
        with PostgresRepository(database_url).connection() as connection:
            report = undo_load(
                connection,
                selection,
                expected_facts=expect_facts,
                expected_sha256=expect_sha256,
                actor_key=actor,
                reason=reason,
                restore_reason=restore_reason,
            )
    except (DatabasePreflightError, UndoLoadError) as error:
        _fail("undo load failed", error)
    _print_undo_report(report)


def _parse_iso_instant(raw: str, option: str) -> datetime:
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        raise typer.BadParameter(f"{option} must be an ISO 8601 timestamp with offset") from None
    if value.tzinfo is None or value.utcoffset() is None:
        raise typer.BadParameter(f"{option} must be an ISO 8601 timestamp with offset")
    return value


def _print_load_summary(summary: LoadSummary) -> None:
    typer.echo(f"window_run: {summary.window_run}")
    typer.echo(f"periods: {summary.first_period} to {summary.last_period}")
    typer.echo(f"runs: {summary.runs}")
    typer.echo(f"first_run_started_at: {summary.first_run_started_at.isoformat()}")
    typer.echo(f"last_run_started_at: {summary.last_run_started_at.isoformat()}")
    typer.echo(f"facts: {summary.facts}")
    typer.echo(f"accepted_by_system: {summary.accepted_by_system}")
    typer.echo(f"accepted_by_person: {summary.accepted_by_person}")
    typer.echo(f"already_revoked: {summary.already_revoked}")
    typer.echo(f"other: {summary.other}")
    typer.echo(f"fact_ids_sha256: {summary.fact_ids_sha256}")
    typer.echo(f"public_rows_affected: {summary.public_rows_affected}")
    typer.echo(f"public_rows_total: {summary.public_rows_total}")


def _print_undo_report(report: UndoReport) -> None:
    _print_load_summary(report.summary)
    typer.echo(f"revoked: {report.revoked}")
    typer.echo(f"restored: {report.restored}")
    typer.echo(f"batches: {report.batches}")
    typer.echo(f"public_rows_remaining: {report.public_rows_remaining}")


@app.command("calculate-metrics")
def calculate_metrics(config_dir: Path = Path("config")) -> None:
    """Calculate every active metric from the current publishable facts."""
    database_url = _require_database(get_settings())
    bundle, git_sha = _load_reviewed_bundle(config_dir)
    latest = {
        item.code: item
        for item in sorted(bundle.metrics.metrics, key=lambda item: item.definition_version)
    }
    failed = False
    for metric in latest.values():
        if metric.lifecycle is not DefinitionLifecycle.ACTIVE:
            continue
        try:
            with PostgresRepository(database_url).connection() as connection:
                report = calculate_metric(connection, metric, git_sha=git_sha)
        except (DatabasePreflightError, MetricRunError) as error:
            typer.echo(f"metric {metric.code} failed: {error}", err=True)
            failed = True
            continue
        typer.echo(
            f"metric {metric.code} {report.status}: run={report.calculation_run_id} "
            f"created={report.created} reused={report.reused} skipped={len(report.skipped)}"
        )
        for item in report.skipped:
            typer.echo(f"  no value for {item.institution_code} {item.period_end}: {item.reason}")
    if failed:
        raise typer.Exit(code=1)


@app.command("publish-metrics")
def publish_metrics() -> None:
    """Make the public metrics table match the current publishable values."""
    database_url = _require_database(get_settings())
    try:
        with PostgresRepository(database_url).connection() as connection:
            report = publish_bank_metrics(connection)
    except (DatabasePreflightError, PublicMetricsError) as error:
        _fail("metric publication failed", error)
    typer.echo(
        f"public metrics published: inserted={report.inserted} removed={report.removed} "
        f"unchanged={report.unchanged}"
    )


@app.command("review-fact")
def review_fact(
    reported_fact_id: int,
    decision: HumanDecision,
    actor: str = typer.Option(..., help="Stable reviewer key, for example an initials code."),
    reason: str = typer.Option(...),
    expected_head: int | None = typer.Option(
        None, help="Decision id this review extends. Omit it only for a fact without decisions."
    ),
) -> None:
    """Record one human review decision for a stored fact."""
    database_url = _require_database(get_settings())
    try:
        with PostgresRepository(database_url).connection() as connection:
            decision_id = record_human_decision(
                connection,
                reported_fact_id=reported_fact_id,
                decision=decision.value,
                actor_key=actor,
                reason=reason,
                expected_head_decision_id=expected_head,
            )
    except (DatabasePreflightError, RegulatorySliceError) as error:
        _fail("review decision failed", error)
    typer.echo(f"review decision recorded: {decision_id}")


@app.command("flag-fact")
def flag_fact_command(
    reported_fact_id: int,
    severity: FlagSeverity,
    code: str = typer.Option(..., help="Quality issue code."),
    actor: str = typer.Option(..., help="Stable reviewer key, for example an initials code."),
    reason: str = typer.Option(...),
) -> None:
    """Flag a stored fact with a quality issue and revoke it if accepted."""
    database_url = _require_database(get_settings())
    try:
        with PostgresRepository(database_url).connection() as connection:
            issue_id = flag_fact(
                connection,
                reported_fact_id=reported_fact_id,
                severity=severity.value,
                code=code,
                actor_key=actor,
                reason=reason,
            )
    except (DatabasePreflightError, QualityIssueError) as error:
        _fail("flag fact failed", error)
    typer.echo(f"quality issue recorded: {issue_id}")


@app.command("list-issues")
def list_issues_command() -> None:
    """List all open quality issues, highest severity first."""
    database_url = _require_database(get_settings())
    try:
        with PostgresRepository(database_url).connection() as connection:
            issues = list_open_issues(connection)
    except (DatabasePreflightError, QualityIssueError) as error:
        _fail("list issues failed", error)
    if not issues:
        typer.echo("no open quality issues")
        return
    for issue in issues:
        links: list[str] = []
        if issue.reported_fact_id is not None:
            links.append(f"fact={issue.reported_fact_id}")
        if issue.ingestion_run_id is not None:
            links.append(f"ingestion_run={issue.ingestion_run_id}")
        if issue.calculation_run_id is not None:
            links.append(f"calculation_run={issue.calculation_run_id}")
        link_text = f" {' '.join(links)}" if links else ""
        details_text = f" details={canonical_json(issue.details)}" if issue.details else ""
        typer.echo(
            f"id={issue.id} severity={issue.severity} code={issue.code} "
            f"detected_at={issue.detected_at.isoformat()}{link_text}{details_text}"
        )


@app.command("resolve-issue")
def resolve_issue_command(
    quality_issue_id: int,
    actor: str = typer.Option(..., help="Stable reviewer key, for example an initials code."),
    reason: str = typer.Option(...),
) -> None:
    """Resolve one open quality issue as a human reviewer."""
    database_url = _require_database(get_settings())
    try:
        with PostgresRepository(database_url).connection() as connection:
            resolve_issue(
                connection,
                quality_issue_id=quality_issue_id,
                actor_key=actor,
                reason=reason,
            )
    except (DatabasePreflightError, QualityIssueError) as error:
        _fail("resolve issue failed", error)
    typer.echo(f"quality issue resolved: {quality_issue_id}")


def _parse_banxico_month(raw: str, option: str) -> date:
    if _CLI_MONTH_RE.fullmatch(raw) is None:
        raise typer.BadParameter(f"{option} must use YYYY-MM format")
    year_text, month_text = raw.split("-")
    try:
        return date(int(year_text), int(month_text), 1)
    except ValueError:
        raise typer.BadParameter(f"{option} must use YYYY-MM format") from None


def _month_end(month_start: date) -> date:
    if month_start.month == 12:
        return date(month_start.year, 12, 31)
    return date(month_start.year, month_start.month + 1, 1) - timedelta(days=1)


def _banxico_range(from_period: str, to_period: str) -> tuple[date, date]:
    start = _parse_banxico_month(from_period, "--from")
    end = _month_end(_parse_banxico_month(to_period, "--to"))
    if start > end:
        raise typer.BadParameter("--from must not follow --to")
    return start, end


def _render_banxico_csv(
    response: SieResponse,
    *,
    source_url: str,
    response_sha256: str,
) -> tuple[str, int]:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        [
            "series_code",
            "series_id",
            "title",
            "date",
            "value",
            "status",
            "source_url",
            "response_sha256",
        ]
    )
    row_count = 0
    for series in response.series:
        for observation in series.observations:
            value = "" if observation.value is None else format(observation.value, "f")
            writer.writerow(
                [
                    series.code,
                    series.series_id,
                    series.title,
                    observation.date.isoformat(),
                    value,
                    observation.status,
                    source_url,
                    response_sha256,
                ]
            )
            row_count += 1

    inpc = response.by_code("inpc")
    for item in annual_inflation(inpc):
        writer.writerow(
            [
                ANNUAL_INFLATION_CODE,
                inpc.series_id,
                inpc.title,
                item.date.isoformat(),
                format(item.value, "f"),
                "calculated",
                source_url,
                response_sha256,
            ]
        )
        row_count += 1
    return buffer.getvalue(), row_count


def _parse_banxico_content(
    content: bytes,
    *,
    start: date | None,
    end: date | None,
    source_file: str,
) -> SieResponse:
    parsed = parse_sie_response(content, source_file=source_file)
    if start is not None and end is not None:
        if any(
            not start <= item.date <= end
            for series in parsed.series
            for item in series.observations
        ):
            raise SieError("the response has dates outside the requested months")
        for series in parsed.series:
            if not series.observations:
                raise SieError(f"series {series.series_id} has no data in the requested months")
    return parsed


@app.command("read-banxico")
def read_banxico_command(
    from_period: Annotated[str, typer.Option("--from", help="First month in YYYY-MM format.")],
    to_period: Annotated[str, typer.Option("--to", help="Last month in YYYY-MM format.")],
    output: Annotated[Path, typer.Option("--output", help="CSV file to write.")],
    response_path: Annotated[
        Path | None,
        typer.Option("--response", help="Saved Banxico SIE JSON response; needs no token."),
    ] = None,
    save_response_path: Annotated[
        Path | None,
        typer.Option(
            "--save-response",
            help="Write the exact Banxico SIE API response JSON to this file.",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite existing output or saved response files."),
    ] = False,
) -> None:
    """Read the Banxico SIE series and write a CSV with annual inflation."""
    start, end = _banxico_range(from_period, to_period)
    if response_path is not None and output.resolve() == response_path.resolve():
        raise typer.BadParameter("--output must not be the saved response")
    if save_response_path is not None:
        if save_response_path.resolve() == output.resolve():
            raise typer.BadParameter("--save-response must not be the same as --output")
        if (
            response_path is not None
            and save_response_path.resolve() == response_path.resolve()
        ):
            raise typer.BadParameter("--save-response must not be the saved response input")
    if output.exists() and not force:
        _fail(
            "banxico read failed",
            SieError(f"output already exists: {output} (use --force to overwrite)"),
        )
    if save_response_path is not None and save_response_path.exists() and not force:
        _fail(
            "banxico read failed",
            SieError(
                f"saved response already exists: {save_response_path} "
                "(use --force to overwrite)"
            ),
        )

    token: SecretStr | None = None
    if response_path is not None:
        try:
            content = response_path.read_bytes()
        except OSError:
            _fail("banxico read failed", SieError("the saved response file could not be read"))
        if save_response_path is not None:
            token = get_settings().banxico_token
    else:
        settings = get_settings()
        token = settings.banxico_token
        if token is None or not token.get_secret_value():
            _fail(
                "banxico read failed",
                SieError("MBM_BANXICO_TOKEN or BANXICO_API_KEY is not configured"),
            )
        try:
            with httpx.Client(
                timeout=SIE_TIMEOUT_SECONDS, follow_redirects=False
            ) as client:
                content = fetch_sie(client, token, start, end)
        except SieError as error:
            _fail("banxico read failed", error)

    if token is not None:
        secret = token.get_secret_value()
        if secret and secret.encode("utf-8") in content:
            _fail(
                "banxico read failed",
                SieError("the Banxico SIE response contains the API token"),
            )

    try:
        parsed = _parse_banxico_content(
            content,
            start=start,
            end=end,
            source_file="" if response_path is None else response_path.name,
        )
        # A saved file does not say which address it came from.
        source_url = sie_url(start, end) if response_path is None else ""
        csv_text, row_count = _render_banxico_csv(
            parsed,
            source_url=source_url,
            response_sha256=sha256(content).hexdigest(),
        )
    except (SieError, ValueError) as error:
        _fail("banxico read failed", error)

    if save_response_path is not None:
        try:
            save_response_path.parent.mkdir(parents=True, exist_ok=True)
            save_response_path.write_bytes(content)
        except OSError:
            _fail(
                "banxico read failed",
                SieError("the saved response could not be written"),
            )
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(csv_text.encode("utf-8"))
    except OSError:
        _fail("banxico read failed", SieError("the CSV output could not be written"))
    inflation_count = len(annual_inflation(parsed.by_code("inpc")))
    typer.echo(
        f"banxico csv written: rows={row_count} inflation_rows={inflation_count} output={output}"
    )


def _read_sofipo_results(
    files: Path,
) -> tuple[list[SofipoSeriesResult], list[SofipoCapitalResult], int]:
    workbook = files / "SH_Sofipos.xlsm"
    pdf_paths = sorted(files.glob("ICAP_SOFIPOS_*.pdf"), key=lambda path: path.name)
    exit_code = 0
    series_results: list[SofipoSeriesResult] = []
    capital_results: list[SofipoCapitalResult] = []
    if not workbook.is_file():
        typer.echo(f"series {workbook.name}: not found, so no history was read", err=True)
    else:
        try:
            content = workbook.read_bytes()
            series = parse_sofipo_series(content, workbook.name)
        except (OSError, SofipoSourceError) as error:
            code = getattr(error, "code", "file_read_error")
            typer.echo(f"series {workbook.name}: error {code}: {error}", err=True)
            exit_code = 1
        else:
            series_results.append(series)
            good_months = {(item.period, item.company_code) for item in series.values}
            failed_months = {
                (item.period, item.company_code)
                for item in series.failed_checks
                if item.code
                in ("accounting_identity_failed", "accounting_identity_incomplete")
            }
            typer.echo(
                f"series {workbook.name}: values={len(series.values)} "
                f"verified_company_months={len(good_months)} "
                f"failed_company_months={len(failed_months)} "
                f"failed_checks={len(series.failed_checks)}"
            )
            for failure in series.failed_checks:
                typer.echo(
                    f"  failed check: {failure.period} {failure.company_code} "
                    f"{failure.code} {failure.reason}"
                )
    names: dict[str, str] = {}
    for path in pdf_paths:
        try:
            content = path.read_bytes()
            capital = parse_sofipo_capital(content, path.name)
        except (OSError, SofipoSourceError) as error:
            code = getattr(error, "code", "file_read_error")
            typer.echo(f"capital {path.name}: error {code}: {error}", err=True)
            exit_code = 1
            continue
        capital_results.append(capital)
        counts = Counter(row.status for row in capital.rows)
        total = capital.total_check
        extras = ""
        if total.net_capital_difference is not None and total.net_capital_difference != 0:
            extras += f" total_net_diff={total.net_capital_difference}"
        if total.requirement_difference is not None and total.requirement_difference != 0:
            extras += f" total_req_diff={total.requirement_difference}"
        typer.echo(
            f"capital {path.name} {capital.period}: verified={counts['verified']} "
            f"not_available={counts['not_available']} "
            f"not_verified={counts['not_verified']}{extras}"
        )
        # A crossed code would show here as a name that changes; most changes are real renames.
        for row in capital.rows:
            if not row.code:
                continue
            before = names.get(row.code, row.printed_name)
            names[row.code] = row.printed_name
            if comparable_company_name(before) != comparable_company_name(row.printed_name):
                typer.echo(f"  new name for {row.code}: {before} -> {row.printed_name}")
    return series_results, capital_results, exit_code


@app.command("read-cnbv-sofipo")
def read_cnbv_sofipo(
    files: Annotated[Path, typer.Option("--files", help="Directory with the source files.")],
    output_dir: Annotated[
        Path, typer.Option("--output-dir", help="Directory for the two CSV outputs.")
    ],
    force: Annotated[
        bool, typer.Option("--force", help="Overwrite existing CSV outputs.")
    ] = False,
) -> None:
    """Read official CNBV SOFIPO files and write only verified values."""
    if not files.is_dir():
        typer.echo(f"file error: source directory not found: {files}", err=True)
        raise typer.Exit(code=1)
    workbook = files / "SH_Sofipos.xlsm"
    pdf_paths = sorted(files.glob("ICAP_SOFIPOS_*.pdf"), key=lambda path: path.name)
    if not workbook.is_file() and not pdf_paths:
        typer.echo(f"file error: no SOFIPO source file in {files}", err=True)
        raise typer.Exit(code=1)
    series_path = output_dir / "sofipo_series.csv"
    capital_path = output_dir / "sofipo_capital.csv"
    if not force and (series_path.exists() or capital_path.exists()):
        typer.echo(
            f"file error: output already exists in {output_dir}; use --force to overwrite",
            err=True,
        )
        raise typer.Exit(code=1)
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        typer.echo(f"file error: output directory unavailable: {error}", err=True)
        raise typer.Exit(code=1) from None

    series_results, capital_results, exit_code = _read_sofipo_results(files)
    series_rows: list[dict[str, object]] = []
    capital_rows: list[dict[str, object]] = []
    for series in series_results:
        series_rows.extend(
            iter_series_rows(
                series,
                source_file=series.source_file,
                source_sha256=series.source_sha256,
            )
        )
    for capital in capital_results:
        capital_rows.extend(
            iter_capital_rows(
                capital,
                source_file=capital.source_file,
                source_sha256=capital.source_sha256,
            )
        )
    try:
        write_series_csv(series_path, series_rows)
        write_capital_csv(capital_path, capital_rows)
    except OSError as error:
        typer.echo(f"file error: could not write outputs: {error}", err=True)
        raise typer.Exit(code=1) from None
    if exit_code:
        raise typer.Exit(code=1)


@app.command("load-official-indicators")
def load_official_indicators_command(
    capital_files: Annotated[
        Path | None,
        typer.Option("--capital-files", help="Folder with ICAP_BM_*.pdf and BE_BM_*.xlsx files."),
    ] = None,
    sofipo_files: Annotated[
        Path | None,
        typer.Option("--sofipo-files", help="Folder with the SOFIPO workbook and PDFs."),
    ] = None,
    banxico_response: Annotated[
        Path | None,
        typer.Option("--banxico-response", help="Saved Banxico SIE JSON response file."),
    ] = None,
    accept_missing: Annotated[
        bool,
        typer.Option(
            "--accept-missing",
            help="Record that the source withdrew stored values. Review the list first.",
        ),
    ] = False,
    isolate_capital_conflict: Annotated[
        bool,
        typer.Option(
            "--isolate-capital-conflicts",
            help="Capital files: store no value for the banks whose files disagree, instead of "
            "stopping. Only for the throwaway public build.",
        ),
    ] = False,
    config_dir: Path = Path("config"),
) -> None:
    """Load bank capital, SOFIPO, or Banxico indicators."""
    selected = sum(
        item is not None for item in (capital_files, sofipo_files, banxico_response)
    )
    if selected != 1:
        raise typer.BadParameter(
            "use exactly one of --capital-files, --sofipo-files, or --banxico-response"
        )
    database_url = _require_database(get_settings())
    try:
        git_sha = resolve_git_sha(config_dir)
    except ProvenanceError as error:
        _fail("reviewed configuration unavailable", error)
    records: list[IndicatorRecord] = []
    if capital_files is not None:
        if not capital_files.is_dir():
            typer.echo(f"capital folder not found: {capital_files}", err=True)
            raise typer.Exit(code=1)
        months, fatal = _read_capital_months(
            capital_files, isolate_conflicts=isolate_capital_conflict
        )
        if fatal or any(month.status == "conflict" for month in months):
            raise typer.Exit(code=1)
        records.extend(bank_capital_records(months))
    elif sofipo_files is not None:
        if not sofipo_files.is_dir():
            typer.echo(f"file error: source directory not found: {sofipo_files}", err=True)
            raise typer.Exit(code=1)
        workbook = sofipo_files / "SH_Sofipos.xlsm"
        pdf_paths = sorted(sofipo_files.glob("ICAP_SOFIPOS_*.pdf"), key=lambda path: path.name)
        if not workbook.is_file() and not pdf_paths:
            typer.echo(f"file error: no SOFIPO source file in {sofipo_files}", err=True)
            raise typer.Exit(code=1)
        series_results, capital_results, exit_code = _read_sofipo_results(sofipo_files)
        if exit_code:
            raise typer.Exit(code=1)
        for series in series_results:
            records.extend(sofipo_series_records(series))
        for capital in capital_results:
            records.extend(sofipo_capital_records(capital))
    else:
        assert banxico_response is not None
        try:
            content = banxico_response.read_bytes()
        except OSError:
            _fail(
                "official indicator load failed",
                SieError("the saved response file could not be read"),
            )
        try:
            parsed = _parse_banxico_content(
                content,
                start=None,
                end=None,
                source_file=banxico_response.name,
            )
            records.extend(banxico_records(parsed))
        except (SieError, ValueError) as error:
            _fail("official indicator load failed", error)
    try:
        with PostgresRepository(database_url).connection() as connection:
            report = load_official_indicators(
                connection, records, git_sha=git_sha, accept_missing=accept_missing
            )
    except (DatabasePreflightError, OfficialIndicatorsError) as error:
        _fail("official indicator load failed", error)
    typer.echo(
        f"official indicators loaded: inserted={report.inserted} revised={report.revised} "
        f"unchanged={report.unchanged} absent={report.absent}"
    )
    if report.absent:
        typer.echo(
            f"warning: {report.absent} stored values are not in these files; they were kept",
            err=True,
        )


@app.command("publish-official-indicators")
def publish_official_indicators_command() -> None:
    """Make the public official indicators table match the latest revisions."""
    database_url = _require_database(get_settings())
    try:
        with PostgresRepository(database_url).connection() as connection:
            report = publish_official_indicators(connection)
    except (DatabasePreflightError, OfficialIndicatorsError) as error:
        _fail("official indicator publication failed", error)
    typer.echo(
        f"official indicators published: inserted={report.inserted} removed={report.removed} "
        f"unchanged={report.unchanged}"
    )


@app.command("download-health-files")
def download_health_files_command(
    output: Annotated[
        Path,
        typer.Option("--output", help="Directory for the CNBV health source files."),
    ],
    months: Annotated[
        int,
        typer.Option("--months", help="Number of months up to the current Mexico City month."),
    ] = DEFAULT_MONTHS,
) -> None:
    """Download the CNBV bank and SOFIPO files used for public health data."""
    try:
        records = download_health_files(output, months=months)
    except HealthFilesError as error:
        _fail("health file download failed", error)
    typer.echo("month    kind            file                    status         bytes")
    for record in records:
        size = "" if record.size_bytes is None else str(record.size_bytes)
        typer.echo(
            f"{record.month:<8} {record.kind:<15} {record.filename:<23} {record.status:<14} {size}"
        )


@app.command("export-public-health")
def export_public_health_command(
    output: Annotated[Path, typer.Option("--output", help="Public salud.json to write.")],
    current: Annotated[
        Path | None,
        typer.Option("--current", help="Currently published salud.json for merging."),
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="Overwrite an existing output file.")
    ] = False,
) -> None:
    """Export the public bank health JSON from the configured database."""
    database_url = _require_database(get_settings())
    try:
        with PostgresRepository(database_url).connection() as connection:
            result = export_public_health(
                connection,
                output=output,
                current_path=current,
                force=force,
            )
    except (
        PublicDataError,
        PublicHealthPersistenceError,
        DatabasePreflightError,
    ) as error:
        _fail("public health export failed", error)
    typer.echo(
        f"public health written: output={output} changed={str(result.changed).lower()} "
        f"changes={len(result.changes)}"
    )


@app.command("read-savings-rates")
def read_savings_rates_command(
    output: Annotated[Path, typer.Option("--output", help="JSON file for published rates.")],
    state: Annotated[Path, typer.Option("--state", help="JSON file for the next state.")],
    previous_state: Annotated[
        Path | None,
        typer.Option("--previous-state", help="State from the last successful run."),
    ] = None,
    saved_pages: Annotated[
        Path | None,
        typer.Option("--saved-pages", help="JSON map of URL to saved local page."),
    ] = None,
    reading: Annotated[
        Path | None,
        typer.Option("--reading", help="JSON snapshot of this reading for drop reports."),
    ] = None,
    config_dir: Annotated[
        Path, typer.Option("--config-dir", help="Editorial configuration directory.")
    ] = Path("config"),
) -> None:
    """Read advertised savings rates and write rates.json plus state.json."""
    try:
        document = load_savings_rates_document(config_dir / "savings_rates.yml")
    except ConfigValidationError as error:
        _fail("savings rates configuration failed", error)

    generated = mexico_city_date(datetime.now(UTC))
    previous: SavingsState
    unreadable = False
    if previous_state is not None:
        previous, state_error = load_state_file(previous_state, generated)
        if state_error is not None:
            unreadable = True
            typer.echo(
                f"warning: {state_error}; values stay pending until a later day confirms",
                err=True,
            )
    else:
        previous = SavingsState()
    try:
        if saved_pages is not None:
            reader = SavedPagesReader(saved_pages)
            run = run_savings_rates(document, reader, previous, unreadable, generated)
        else:
            with PoliteHttpReader() as http_reader:
                run = run_savings_rates(document, http_reader, previous, unreadable, generated)
    except SavingsRatesError as error:
        _fail("savings rates read failed", error)

    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        state.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(run.payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        state.write_text(state_json(run.state), encoding="utf-8")
        if reading is not None:
            reading.parent.mkdir(parents=True, exist_ok=True)
            reading.write_text(
                reading_json(document, run.evaluations, generated),
                encoding="utf-8",
            )
    except OSError as error:
        _fail("savings rates write failed", error)

    report = format_report(document, run.evaluations)
    typer.echo(report)
    written = f"written: output={output} state={state}"
    if reading is not None:
        written += f" reading={reading}"
    typer.echo(written)


@app.command("savings-backup-gate")
def savings_backup_gate_command(
    commits: Annotated[
        Path, typer.Option("--commits", help="GitHub commits of tasas.json, newest first.")
    ],
    manual: Annotated[
        bool, typer.Option("--manual", help="A person started the workflow.")
    ] = False,
) -> None:
    """Print whether GitHub must read savings rates because the laptop stopped publishing."""
    try:
        decision = decide_backup(
            parse_commits(load_json_file(commits)), now=datetime.now(UTC), manual=manual
        )
    except (OSError, json.JSONDecodeError, ValueError) as error:
        _fail("savings backup gate failed", error)
    typer.echo(f"run={'true' if decision.run else 'false'}")
    typer.echo(f"notice={decision.notice}")


@app.command("report-savings-rate-drops")
def report_savings_rate_drops_command(
    current_reading: Annotated[
        Path, typer.Option("--current-reading", help="reading.json from this run.")
    ],
    output: Annotated[Path, typer.Option("--output", help="Markdown drop report to write.")],
    drops: Annotated[
        Path, typer.Option("--drops", help="JSON file of currently dropped products.")
    ],
    previous_reading: Annotated[
        Path | None,
        typer.Option("--previous-reading", help="reading.json from the previous run."),
    ] = None,
    previous_drops: Annotated[
        Path | None,
        typer.Option("--previous-drops", help="drops.json from the previous run."),
    ] = None,
    previous_rates: Annotated[
        Path | None,
        typer.Option("--previous-rates", help="rates.json from the previous run."),
    ] = None,
    previous_state: Annotated[
        Path | None,
        typer.Option("--previous-state", help="state.json from the previous run."),
    ] = None,
) -> None:
    """Compare the previous savings-rate reading with the current one and write a drop report."""
    try:
        current = parse_reading_snapshot(load_json_file(current_reading))
        persisted_drops = (
            parse_drops_snapshot(load_json_file(previous_drops))
            if previous_drops is not None
            else ()
        )
        first_run = (
            previous_reading is None
            and previous_rates is None
            and previous_state is None
            and previous_drops is None
        )
        if previous_reading is not None:
            previous = parse_reading_snapshot(load_json_file(previous_reading))
        elif previous_rates is not None:
            previous = readings_from_rates_payload(load_json_file(previous_rates))
        elif previous_state is not None:
            previous = readings_from_previous_state(
                load_previous_state_for_drops(previous_state),
                current,
            )
        else:
            previous = {}
        open_drops = compare_savings_rate_drops(
            previous_readings=previous,
            previous_drops=persisted_drops,
            current_readings=current,
            first_run=first_run,
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        drops.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(render_drop_report_markdown(open_drops), encoding="utf-8")
        drops.write_text(
            json.dumps(drops_to_dict(open_drops), ensure_ascii=False, indent=2, allow_nan=False)
            + "\n",
            encoding="utf-8",
        )
    except (OSError, json.JSONDecodeError, ValueError) as error:
        _fail("savings rate drop report failed", error)
    typer.echo(f"drops: {len(open_drops)}")
    typer.echo(f"written: output={output} drops={drops}")


def _public_read_on(raw: str) -> date:
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw) is None:
        raise PublicDataError("--read-on must use YYYY-MM-DD format")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise PublicDataError("--read-on must be a valid YYYY-MM-DD date") from None


@app.command("export-public-banxico")
def export_public_banxico_command(
    response_path: Annotated[
        Path, typer.Option("--response", help="Saved Banxico SIE JSON response.")
    ],
    read_on: Annotated[
        str, typer.Option("--read-on", help="Reading date in YYYY-MM-DD format.")
    ],
    output: Annotated[Path, typer.Option("--output", help="Public banxico.json to write.")],
) -> None:
    """Build the public banxico.json file from a saved Banxico SIE response."""
    try:
        parsed_read_on = _public_read_on(read_on)
        today = mexico_city_date(datetime.now(UTC))
        if parsed_read_on > today:
            raise PublicDataError(
                f"--read-on {parsed_read_on.isoformat()} is in the future "
                f"(today in Mexico City is {today.isoformat()})"
            )
        try:
            content = response_path.read_bytes()
        except OSError:
            raise PublicDataError(
                f"the Banxico response file could not be read: {response_path}"
            ) from None
        payload = build_banxico_payload(
            content,
            read_on=parsed_read_on,
            source_file=response_path.name,
        )
        write_payload_atomic(output, payload)
    except (PublicDataError, SieError) as error:
        _fail("public banxico export failed", error)
    typer.echo(f"public banxico written: output={output} read_on={read_on}")


@app.command("export-public-rates")
def export_public_rates_command(
    rates_path: Annotated[
        Path, typer.Option("--rates", help="rates.json produced by read-savings-rates.")
    ],
    output: Annotated[Path, typer.Option("--output", help="Public tasas.json to write.")],
) -> None:
    """Remove cita from rates.json and write the public tasas.json file."""
    try:
        try:
            raw = rates_path.read_bytes()
        except OSError:
            raise PublicDataError(f"the rates file could not be read: {rates_path}") from None
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise PublicDataError("rates file is not valid UTF-8") from None
        try:
            payload = json.loads(
                text,
                object_pairs_hook=_strict_json_object,
                parse_constant=_reject_json_constant,
            )
        except (json.JSONDecodeError, RecursionError):
            raise PublicDataError("rates file is not valid JSON") from None
        today = mexico_city_date(datetime.now(UTC))
        public_payload = build_public_rates_payload(payload, today=today)
        write_payload_atomic(output, public_payload)
    except PublicDataError as error:
        _fail("public rates export failed", error)
    typer.echo(f"public rates written: output={output}")


def _strict_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PublicDataError(f"rates file contains a duplicate key: {key!r}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> object:
    raise PublicDataError(f"rates file contains a non-finite number: {value}")


@app.command("export-public-cards")
def export_public_cards_command(
    cards_path: Annotated[
        Path,
        typer.Option("--cards", help="CSV produced by read-banxico-cards."),
    ],
    output: Annotated[
        Path,
        typer.Option("--output", help="Public tarjetas.json to write."),
    ],
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite an existing JSON output file."),
    ] = False,
) -> None:
    """Build the public tarjetas.json file from the cards CSV."""
    if output.exists() and not force:
        typer.echo(f"output file exists (use --force to overwrite): {output}", err=True)
        raise typer.Exit(code=1)
    try:
        today = mexico_city_date(datetime.now(UTC))
        public_payload = build_public_cards_payload(cards_path, generado=today)
        write_payload_atomic(output, public_payload)
    except PublicDataError as error:
        _fail("public cards export failed", error)
    typer.echo(f"public cards written: output={output} generated={today.isoformat()}")


@app.command("apply-public-cards")
def apply_public_cards_command(
    new_path: Annotated[
        Path,
        typer.Option("--new", help="Candidate public tarjetas.json file."),
    ],
    target_path: Annotated[
        Path,
        typer.Option("--target", help="tarjetas.json path in the work branch."),
    ],
    history_path: Annotated[
        Path,
        typer.Option("--history", help="cambios-tarjetas.json path in the work branch."),
    ],
) -> None:
    """Apply a checked tarjetas.json candidate and append same-month changes."""
    try:
        today = mexico_city_date(datetime.now(UTC))
        apply_public_cards_update(
            new_path,
            target_path,
            history_path,
            today=today,
        )
    except PublicDataError as error:
        _fail("public cards update failed", error)


@app.command("check-public-data")
def check_public_data_command(
    kind: Annotated[
        str,
        typer.Option("--kind", help="Public file kind: tasas, banxico, salud, or tarjetas."),
    ],
    new_file: Annotated[
        Path, typer.Option("--new", help="Candidate public JSON file.")
    ],
    current_file: Annotated[
        Path | None,
        typer.Option("--current", help="Currently published public JSON file."),
    ] = None,
    accept_revisions: Annotated[
        bool,
        typer.Option(
            "--accept-revisions",
            help="Accept past values that were changed after a person checked them.",
        ),
    ] = False,
    changes_output: Annotated[
        Path | None,
        typer.Option(
            "--changes-output",
            help="Write accepted salud change records to this JSON file.",
        ),
    ] = None,
    config_dir: Annotated[
        Path, typer.Option("--config-dir", help="Editorial configuration directory.")
    ] = Path("config"),
) -> None:
    """Validate the last gate before publishing a public data file."""
    try:
        if kind != "salud" and changes_output is not None:
            raise PublicDataError("--changes-output is only for --kind salud")
        if kind == "tasas":
            try:
                document = load_savings_rates_document(config_dir / "savings_rates.yml")
            except ConfigValidationError as error:
                raise PublicDataError(f"cannot load official domains: {error}") from None
            official_domains = {
                institution.name: institution.official_domains
                for institution in document.institutions
            }
            today = mexico_city_date(datetime.now(UTC))
            check_tasas_file(
                new_file,
                current_file,
                official_domains=official_domains,
                today=today,
            )
        elif kind == "banxico":
            today = mexico_city_date(datetime.now(UTC))
            check_banxico_file(
                new_file,
                current_file,
                today=today,
                accept_revisions=accept_revisions,
            )
        elif kind == "salud":
            today = mexico_city_date(datetime.now(UTC))
            _, changes = check_health_file(
                new_file,
                current_file,
                accept_revisions=accept_revisions,
                today=today,
            )
            if changes_output is not None:
                write_payload_atomic(changes_output, changes)
        elif kind == "tarjetas":
            today = mexico_city_date(datetime.now(UTC))
            check_cards_file(
                new_file, current_file, today=today, accept_revisions=accept_revisions
            )
        else:
            raise PublicDataError("--kind must be tasas, banxico, salud, or tarjetas")
    except (PublicDataError, PublicHealthPersistenceError) as error:
        _fail("public data check failed", error)
    typer.echo(
        f"public data check passed: kind={kind} new={new_file}"
        + (f" current={current_file}" if current_file is not None else "")
    )


def _console_safe_text(text: str) -> str:
    encoding = getattr(sys.stdout, "encoding", None)
    if not encoding:
        return text
    try:
        return text.encode(encoding, errors="backslashreplace").decode(encoding)
    except (LookupError, UnicodeError):
        return text.encode("ascii", errors="backslashreplace").decode("ascii")


@app.command("savings-rates-context")
def savings_rates_context_command(
    saved_pages: Annotated[
        Path | None,
        typer.Option("--saved-pages", help="JSON map of URL to saved local page."),
    ] = None,
    config_dir: Annotated[
        Path, typer.Option("--config-dir", help="Editorial configuration directory.")
    ] = Path("config"),
) -> None:
    """Print current fingerprints and skeleton text for review; never writes config."""
    try:
        document = load_savings_rates_document(
            config_dir / "savings_rates.yml", allow_missing_context=True
        )
    except ConfigValidationError as error:
        _fail("savings rates configuration failed", error)

    try:
        if saved_pages is not None:
            reader = SavedPagesReader(saved_pages)
            pages, script_checks = fetch_savings_rates_pages(document, reader)
        else:
            with PoliteHttpReader() as http_reader:
                pages, script_checks = fetch_savings_rates_pages(document, http_reader)
    except SavingsRatesError as error:
        _fail("savings rates context review failed", error)

    institutions = {item.id: item for item in document.institutions}
    for product in document.products:
        if product.pattern is None:
            continue
        institution = institutions[product.institution_id]
        result = pages.get(product.source_url)
        if isinstance(result, FetchedPage) and product.discover_link is not None:
            found = resolve_discover_link(
                result,
                product.discover_link.pattern,
                institution.official_domains,
                institution.official_asset_domains,
            )
            if found.status == "ok" and found.url is not None:
                result = pages.get(found.url)
            else:
                result = PageFailure(
                    SavingsReasonCode.QUOTE_FOUND.value,
                    found.detail or "discover_link failed",
                )
        if isinstance(result, FetchedPage) and product.script_document is not None:
            failure = script_checks.get(product.id)
            if product.id in script_checks and failure is None:
                result = pages.get(product.script_document.url)
            else:
                result = failure or PageFailure(
                    SavingsReasonCode.SCRIPT_DOCUMENT.value, "script was not checked"
                )
        cross_text: str | None = None
        if product.cross_check is not None:
            cross_result = pages.get(product.cross_check.url)
            if isinstance(cross_result, FetchedPage):
                cross_text = cross_result.text
        page_text = result.text if isinstance(result, FetchedPage) else None
        reports = inspect_product_context(
            product, page_text, cross_page_text=cross_text
        )

        typer.echo(_console_safe_text(f"product: {product.id}"))
        if page_text is None:
            detail = (
                f" {result.detail}" if isinstance(result, PageFailure) and result.detail else ""
            )
            code = result.code if isinstance(result, PageFailure) else "missing"
            typer.echo(_console_safe_text(f"  page: {code}{detail}"))
        if product.cross_check is not None and cross_text is None:
            typer.echo("  cross_check page: missing")
        typer.echo("  context_fingerprints:")
        for report in reports:
            if report.key.startswith("requires["):
                continue
            typer.echo(
                _console_safe_text(
                    f"    {report.key}: "
                    f"{report.fingerprint if report.fingerprint is not None else 'MISSING'}"
                )
            )
        requires_reports = [
            report for report in reports if report.key.startswith("requires[")
        ]
        if requires_reports:
            typer.echo("    requires:")
            for report in requires_reports:
                typer.echo(
                    _console_safe_text(
                        f"    - "
                        f"{report.fingerprint if report.fingerprint is not None else 'MISSING'}"
                    )
                )
        typer.echo("  skeleton:")
        for report in reports:
            if not report.windows:
                typer.echo(_console_safe_text(f"    {report.key}: MISSING"))
                continue
            for index, window in enumerate(report.windows, 1):
                suffix = f"[{index}]" if len(report.windows) > 1 else ""
                typer.echo(_console_safe_text(f"    {report.key}{suffix}: {window}"))


if __name__ == "__main__":
    app()
