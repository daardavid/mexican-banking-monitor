"""Download the CNBV files used to build the public bank health dataset."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlsplit

from mx_bank_monitor.domain.savings_rates import mexico_city_date
from mx_bank_monitor.ingestion.cnbv_portfolio import cnbv_ssl_context
from mx_bank_monitor.ingestion.discovery import ArtifactNotFoundHttpError, DiscoveryError
from mx_bank_monitor.ingestion.http import HttpArtifactClient

BASE_URL = "https://portafolioinfo.cnbv.gob.mx/PortafolioInformacion/"
OFFICIAL_HOST = "portafolioinfo.cnbv.gob.mx"
# 13 months of history plus several months of delay at the source.
DEFAULT_MONTHS = 20
REQUEST_INTERVAL_SECONDS = 1.0
MAX_PDF_BYTES = 64 * 1024 * 1024
MAX_XLSX_BYTES = 64 * 1024 * 1024
# SH_Sofipos.xlsm is about 52 MB today. Keep a wide but bounded limit.
MAX_SOFIPO_WORKBOOK_BYTES = 120 * 1024 * 1024
MISSING_MONTH_GRACE_MONTHS = 3
# CNBV has used both spellings: "BE_BM_202410.xlsx" and, since November 2024, "BE BM 202411.xlsx".
NAME_SEPARATORS = ("_", "%20")


class HealthFilesError(RuntimeError):
    """A health source file could not be downloaded or validated."""


@dataclass(frozen=True, slots=True)
class HealthFileRecord:
    month: str
    kind: str
    filename: str
    status: str
    size_bytes: int | None = None


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def requested_months(today: date, count: int) -> list[str]:
    if count < 1 or count > 60:
        raise HealthFilesError("--months must be between 1 and 60")
    result: list[str] = []
    for delta in range(-(count - 1), 1):
        year, month = _shift_month(today.year, today.month, delta)
        result.append(f"{year:04d}{month:02d}")
    return result


def authorize_health_url(url: str) -> str:
    """Allow only HTTPS artifact URLs on the configured CNBV host."""
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise HealthFilesError("health file URL must use https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise HealthFilesError("health file URL must not include credentials")
    if (parts.hostname or "").lower() != OFFICIAL_HOST:
        raise HealthFilesError(f"health file URL host is not {OFFICIAL_HOST}")
    if parts.port not in (None, 443):
        raise HealthFilesError("health file URL port must be 443")
    if parts.query or parts.fragment:
        raise HealthFilesError("health file URL must not include a query or fragment")
    return url


def _check_magic(filename: str, content: bytes) -> None:
    if filename.endswith(".pdf"):
        if not content.startswith(b"%PDF"):
            raise HealthFilesError(f"{filename}: wrong magic bytes (expected a PDF file)")
    elif filename.endswith((".xlsx", ".xlsm")):
        if len(content) < 4 or not content.startswith(b"PK"):
            raise HealthFilesError(f"{filename}: wrong magic bytes (expected an XLSX/XLSM archive)")
    else:
        raise HealthFilesError(f"{filename}: unsupported file type")
    if content.lstrip().lower().startswith((b"<!doctype html", b"<html")):
        raise HealthFilesError(f"{filename}: received HTML instead of a data file")


def _write_file(path: Path, content: bytes) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    except OSError:
        raise HealthFilesError(f"could not write {path}") from None


def _download_one(
    client: HttpArtifactClient,
    *,
    url: str,
    filename: str,
    target: Path,
    max_bytes: int,
    before_request: Callable[[], None],
) -> tuple[str, int | None]:
    before_request()
    try:
        downloaded = client.retrieve(
            url,
            authorize=authorize_health_url,
            max_bytes=max_bytes,
        )
    except ArtifactNotFoundHttpError:
        return "not available", None
    except DiscoveryError as error:
        raise HealthFilesError(f"{filename}: {error.safe_summary}") from None
    content = downloaded.content
    _check_magic(filename, content)
    _write_file(target, content)
    return "found", len(content)


def download_health_files(
    output_dir: Path,
    *,
    months: int = DEFAULT_MONTHS,
    today: date | None = None,
    client: HttpArtifactClient | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> list[HealthFileRecord]:
    """Download the requested CNBV bank and SOFIPO files into output_dir."""
    current_day = mexico_city_date(datetime.now(UTC)) if today is None else today
    month_codes = requested_months(current_day, months)
    banks_dir = output_dir / "banks"
    sofipos_dir = output_dir / "sofipos"
    try:
        banks_dir.mkdir(parents=True, exist_ok=True)
        sofipos_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise HealthFilesError(f"could not create output directory {output_dir}") from None

    first_request = True

    def before_request() -> None:
        nonlocal first_request
        if not first_request:
            sleeper(REQUEST_INTERVAL_SECONDS)
        first_request = False

    records: list[HealthFileRecord] = []
    owned_client = client is None
    if client is None:
        client = HttpArtifactClient(verify=cnbv_ssl_context())
    try:
        for month in month_codes:
            bank_pdf = f"ICAP_BM_{month}.pdf"
            bank_xlsx = f"BE_BM_{month}.xlsx"
            sofipo_pdf = f"ICAP_SOFIPOS_{month}.pdf"
            for kind, folder, filename, max_bytes in (
                ("bank_icap", banks_dir, bank_pdf, MAX_PDF_BYTES),
                ("bank_bulletin", banks_dir, bank_xlsx, MAX_XLSX_BYTES),
                ("sofipo_icap", sofipos_dir, sofipo_pdf, MAX_PDF_BYTES),
            ):
                status, size_bytes = "not available", None
                for separator in NAME_SEPARATORS:
                    status, size_bytes = _download_one(
                        client,
                        url=f"{BASE_URL}{filename.replace('_', separator)}",
                        filename=filename,
                        target=folder / filename,
                        max_bytes=max_bytes,
                        before_request=before_request,
                    )
                    if status == "found":
                        break
                records.append(HealthFileRecord(month, kind, filename, status, size_bytes))

        workbook = "SH_Sofipos.xlsm"
        status, size_bytes = _download_one(
            client,
            url=f"{BASE_URL}{workbook}",
            filename=workbook,
            target=sofipos_dir / workbook,
            max_bytes=MAX_SOFIPO_WORKBOOK_BYTES,
            before_request=before_request,
        )
        records.append(HealthFileRecord("shared", "sofipo_workbook", workbook, status, size_bytes))
    finally:
        if owned_client:
            client.close()

    cutoff_year, cutoff_month = _shift_month(
        current_day.year, current_day.month, -MISSING_MONTH_GRACE_MONTHS
    )
    cutoff = f"{cutoff_year:04d}{cutoff_month:02d}"
    for month in month_codes:
        found = {
            record.kind for record in records if record.month == month and record.status == "found"
        }
        if month < cutoff and not ({"bank_icap", "bank_bulletin"} & found):
            raise HealthFilesError(
                f"{month}: neither ICAP_BM nor BE_BM is available for a month older than "
                f"{MISSING_MONTH_GRACE_MONTHS} months"
            )
    return records
