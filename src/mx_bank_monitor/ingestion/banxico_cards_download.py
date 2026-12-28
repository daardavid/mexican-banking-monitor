"""Download the six Banxico credit card comparison PDFs into one folder."""

from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path
from typing import Final
from urllib.parse import quote, urlsplit

from mx_bank_monitor.ingestion.banxico_cards import CARD_PDF_FILENAMES
from mx_bank_monitor.ingestion.http import HttpArtifactClient, Sleeper

CARDS_BASE_URL: Final = "https://www.banxico.org.mx/tarjetascat/"
REQUEST_DELAY_MILLISECONDS: Final = 1500
MAX_CARD_PDF_BYTES: Final = 5_000_000
PDF_MEDIA_TYPE: Final = "application/pdf"
_ALLOWED_HOSTS: Final = frozenset({"www.banxico.org.mx", "banxico.org.mx"})


class CardsDownloadError(Exception):
    """A Banxico credit card PDF could not be downloaded safely."""


def card_document_url(filename: str) -> str:
    """Return the official URL for one decoded PDF filename."""
    return CARDS_BASE_URL + quote(filename, safe="")


def authorize_banxico_cards_url(url: str) -> str:
    """Only allow HTTPS requests to the Banxico cards section."""
    try:
        parts = urlsplit(url)
    except ValueError:
        raise CardsDownloadError(f"invalid card PDF URL: {url}") from None
    if (
        parts.scheme != "https"
        or (parts.hostname or "").lower() not in _ALLOWED_HOSTS
        or not parts.path.startswith("/tarjetascat/")
        or parts.username is not None
        or parts.password is not None
    ):
        raise CardsDownloadError(f"refusing untrusted Banxico card URL: {url}")
    return url


def _is_pdf_content_type(value: object) -> bool:
    if not isinstance(value, str):
        return False
    media_type = value.split(";", 1)[0].strip().lower()
    return media_type == PDF_MEDIA_TYPE


def _missing_parents(path: Path) -> list[Path]:
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    return missing


def _cleanup_parents(paths: list[Path]) -> None:
    for path in paths:
        try:
            path.rmdir()
        except OSError:
            return


def download_banxico_cards(
    output: Path,
    *,
    client: HttpArtifactClient,
    sleeper: Sleeper | None = None,
) -> tuple[Path, ...]:
    """Download all six PDFs and replace ``output`` only when every file is valid."""
    if output.is_symlink():
        raise CardsDownloadError(f"output folder must not be a symlink: {output}")
    if output.exists() and not output.is_dir():
        raise CardsDownloadError(f"output path is not a folder: {output}")
    missing_parents = _missing_parents(output.parent)
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise CardsDownloadError(f"could not create output parent folder: {error}") from error
    try:
        staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    except OSError as error:
        _cleanup_parents(missing_parents)
        raise CardsDownloadError(f"could not create temporary folder: {error}") from error
    wait: Sleeper = time.sleep if sleeper is None else sleeper
    try:
        for index, filename in enumerate(CARD_PDF_FILENAMES):
            if index:
                wait(REQUEST_DELAY_MILLISECONDS / 1000)
            url = card_document_url(filename)
            try:
                retrieve = getattr(client, "retrieve", None)
                if callable(retrieve):
                    artifact = retrieve(
                        url,
                        authorize=authorize_banxico_cards_url,
                        max_bytes=MAX_CARD_PDF_BYTES,
                    )
                else:
                    artifact = client.download(url)
            except Exception as error:
                raise CardsDownloadError(f"{filename}: download failed: {error}") from error
            content = artifact.content
            if len(content) > MAX_CARD_PDF_BYTES:
                raise CardsDownloadError(
                    f"{filename}: file is larger than {MAX_CARD_PDF_BYTES} bytes"
                )
            if not _is_pdf_content_type(artifact.content_type):
                raise CardsDownloadError(
                    f"{filename}: content type must be application/pdf, "
                    f"got {artifact.content_type!r}"
                )
            if not content.startswith(b"%PDF-"):
                raise CardsDownloadError(f"{filename}: file does not start with %PDF-")
            try:
                (staging / filename).write_bytes(content)
            except OSError as error:
                raise CardsDownloadError(f"{filename}: could not save file: {error}") from error
        try:
            if output.exists():
                shutil.rmtree(output)
            staging.replace(output)
        except OSError as error:
            raise CardsDownloadError(
                f"could not move downloaded cards into {output}: {error}"
            ) from error
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        _cleanup_parents(missing_parents)
        raise
    return tuple(output / filename for filename in CARD_PDF_FILENAMES)
