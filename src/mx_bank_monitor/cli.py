from __future__ import annotations

import csv
import platform
import re
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, NoReturn

import psycopg
import typer
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr

from mx_bank_monitor import __version__
from mx_bank_monitor.config import ConfigValidationError, load_config_bundle
from mx_bank_monitor.config.models import ConfigBundle, DefinitionLifecycle
from mx_bank_monitor.ingestion.artifacts import (
    ArtifactStore,
    LocalArtifactStore,
    SupabaseArtifactStore,
)
from mx_bank_monitor.ingestion.cnbv_capital import (
    CapitalMonth,
    CapitalTable,
    CapitalTableError,
    parse_capital_bulletin,
    parse_capital_pdf,
    reconcile_capital,
)
from mx_bank_monitor.ingestion.cnbv_period_window import period_window
from mx_bank_monitor.ingestion.cnbv_portfolio import CnbvPortfolioAdapter, cnbv_ssl_context
from mx_bank_monitor.ingestion.http import HttpArtifactClient
from mx_bank_monitor.persistence.backfill import BackfillPeriodReport, run_backfill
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
from mx_bank_monitor.persistence.postgres import DatabasePreflightError, PostgresRepository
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
    try:
        bundle = load_config_bundle(config_dir)
    except ConfigValidationError as error:
        typer.echo(f"config validation failed: {error}", err=True)
        raise typer.Exit(code=1) from None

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
        f"alerts={len(bundle.analytics.alerts)}"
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
    for month in months:
        typer.echo(f"period {month.period} {month.status} banks={len(month.rows)}")
        for difference in month.differences:
            typer.echo(f"  difference: {difference}")
    try:
        _write_capital_csv(output, months)
    except OSError as error:
        typer.echo(f"could not write output CSV: {error}", err=True)
        raise typer.Exit(code=1) from None
    conflict = any(month.status == "conflict" for month in months)
    if fatal or conflict:
        raise typer.Exit(code=1)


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


if __name__ == "__main__":
    app()
