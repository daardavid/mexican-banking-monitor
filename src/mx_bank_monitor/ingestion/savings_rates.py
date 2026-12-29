"""Polite reader and orchestration for advertised savings rates."""

from __future__ import annotations

import io
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Protocol
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
import pdfplumber

from mx_bank_monitor.config.savings_models import (
    SavingsProduct,
    SavingsRatesDocument,
    SavingsSourceFormat,
)
from mx_bank_monitor.domain.savings_rate_drops import (
    public_detail,
    reading_to_dict,
    snapshot_from_evaluations,
)
from mx_bank_monitor.domain.savings_rates import (
    FetchedPage,
    PageFailure,
    PageResult,
    ProductEvaluation,
    SavingsRateStatus,
    SavingsReasonCode,
    SavingsState,
    evaluate_document,
    html_title_and_visible_text,
    is_official_url,
    normalize_text,
    page_text_links_and_scripts_from_html,
    parse_previous_state,
    resolve_discover_link,
    resolve_script_src,
    script_names_document,
    state_to_dict,
)

USER_AGENT = "mx-bank-monitor/0.1 (+public savings rates; polite reader)"
DEFAULT_MAX_PAGE_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_ROBOTS_BYTES = 512 * 1024
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_REQUEST_PAUSE_SECONDS = 1.0
DEFAULT_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CHALLENGE_TITLES = (
    "just a moment",
    "attention required",
    "access denied",
    "un momento",
)
_CHALLENGE_MARKERS = (
    "just a moment",
    "checking your browser",
    "cf-chl",
    "captcha",
    "attention required",
    "enable javascript and cookies to continue",
    "challenge-platform",
    "access denied",
    "un momento",
)


class SavingsRatesError(ValueError):
    """A deterministic failure to read a saved map, state, or configuration."""


@dataclass(frozen=True)
class PageRequest:
    url: str
    # None reads a script: raw text, only to check which document it names.
    format: SavingsSourceFormat | None
    official_domains: tuple[str, ...]


class PageReader(Protocol):
    def fetch_pass(
        self, requests: Mapping[str, PageRequest], pass_number: int
    ) -> dict[str, PageResult]: ...


@dataclass(frozen=True)
class DecodedContent:
    text: str
    links: tuple[str, ...] = ()
    scripts: tuple[str, ...] = ()


def decode_content(
    content: bytes, page_format: SavingsSourceFormat | None
) -> DecodedContent:
    if page_format is None:
        return DecodedContent(text=content.decode("utf-8", errors="replace"))
    if page_format is SavingsSourceFormat.HTML:
        raw = content.decode("utf-8", errors="replace")
        text, links, scripts = page_text_links_and_scripts_from_html(raw)
        return DecodedContent(text=text, links=links, scripts=scripts)
    if page_format is SavingsSourceFormat.JSON:
        raw = content.decode("utf-8")
        parsed = json.loads(raw)
        if not isinstance(parsed, (dict, list)):
            raise ValueError("JSON page must be an object or array")
        return DecodedContent(text=normalize_text(raw))
    if page_format is SavingsSourceFormat.PDF:
        try:
            with pdfplumber.open(io.BytesIO(content)) as document:
                pages = [page.extract_text() or "" for page in document.pages]
        except Exception as error:
            raise ValueError("could not read PDF page") from error
        return DecodedContent(text=normalize_text(" ".join(pages)))
    raise ValueError(f"unsupported page format {page_format.value}")


def decode_page(content: bytes, page_format: SavingsSourceFormat) -> str:
    return decode_content(content, page_format).text


def _format_name(page_format: SavingsSourceFormat | None) -> str:
    return "script" if page_format is None else page_format.value


def format_from_url(url: str) -> SavingsSourceFormat:
    path = urlsplit(url).path.lower()
    if path.endswith(".pdf"):
        return SavingsSourceFormat.PDF
    if path.endswith(".json"):
        return SavingsSourceFormat.JSON
    return SavingsSourceFormat.HTML


def _discovered_document_domains(
    institution_official: tuple[str, ...],
    institution_assets: tuple[str, ...],
    url: str,
) -> tuple[str, ...]:
    if format_from_url(url) is SavingsSourceFormat.HTML:
        return institution_official
    return institution_official + institution_assets


def looks_like_challenge(headers: httpx.Headers, content: bytes) -> bool:
    mitigated = headers.get("cf-mitigated", "").casefold()
    if "challenge" in mitigated:
        return True
    raw = content.decode("utf-8", errors="ignore")
    title, visible = html_title_and_visible_text(raw)
    title_text = normalize_text(title).casefold()
    if any(marker in title_text for marker in _CHALLENGE_TITLES):
        return True
    visible_text = normalize_text(visible)
    if len(visible_text) >= 1000:
        return False
    visible_folded = visible_text.casefold()
    return any(marker in visible_folded for marker in _CHALLENGE_MARKERS)


class PoliteHttpReader:
    """Download each URL at most once per pass, respecting robots.txt and pauses."""

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_page_bytes: int = DEFAULT_MAX_PAGE_BYTES,
        request_pause_seconds: float = DEFAULT_REQUEST_PAUSE_SECONDS,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        transport: httpx.BaseTransport | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        if timeout_seconds <= 0 or max_page_bytes <= 0 or request_pause_seconds < 0:
            raise ValueError("reader limits must be positive")
        if max_redirects < 0:
            raise ValueError("max_redirects must not be negative")
        self._max_page_bytes = max_page_bytes
        self._pause = request_pause_seconds
        self._max_redirects = max_redirects
        self._sleep = sleeper or time.sleep
        self._seen_hosts: set[str] = set()
        self._robots_cache: dict[str, tuple[RobotFileParser | None, PageFailure | None]] = {}
        self._terminal_failures: dict[str, PageFailure] = {}
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/pdf,application/json;q=0.9,*/*;q=0.8",
            },
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> PoliteHttpReader:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _wait_for_host(self, url: str) -> None:
        host = (urlsplit(url).netloc or "").lower()
        if host in self._seen_hosts and self._pause > 0:
            self._sleep(self._pause)
        self._seen_hosts.add(host)

    def _get(
        self, url: str, *, max_bytes: int, accept: str | None = None
    ) -> tuple[httpx.Response, bytes] | PageFailure:
        self._wait_for_host(url)
        headers = {"Accept": accept} if accept is not None else None
        request = self._client.build_request("GET", url, headers=headers)
        try:
            response = self._client.send(request, follow_redirects=False, stream=True)
        except httpx.TimeoutException as error:
            return PageFailure(
                SavingsReasonCode.UNREACHABLE.value, f"timeout: {type(error).__name__}"
            )
        except httpx.TransportError as error:
            return PageFailure(
                SavingsReasonCode.UNREACHABLE.value, f"transport: {type(error).__name__}"
            )
        try:
            if response.status_code != 200:
                return response, b""
            declared = response.headers.get("content-length")
            if declared is not None and declared.isdigit() and int(declared) > max_bytes:
                return PageFailure(
                    SavingsReasonCode.TOO_LARGE.value,
                    f"Content-Length {declared} exceeds {max_bytes} bytes",
                )
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    return PageFailure(
                        SavingsReasonCode.TOO_LARGE.value,
                        f"response exceeds {max_bytes} bytes",
                    )
                chunks.append(chunk)
            return response, b"".join(chunks)
        except httpx.TransportError as error:
            return PageFailure(
                SavingsReasonCode.UNREACHABLE.value, f"transport: {type(error).__name__}"
            )
        finally:
            response.close()

    def _robots_allowed(self, url: str) -> PageFailure | None:
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        cached = self._robots_cache.get(origin)
        if cached is None:
            parser, failure = self._read_robots(origin)
            self._robots_cache[origin] = (parser, failure)
        else:
            parser, failure = cached
        if failure is not None:
            return failure
        if parser is not None and not parser.can_fetch(USER_AGENT, url):
            return PageFailure(
                SavingsReasonCode.ROBOTS_DISALLOWED.value,
                f"robots.txt disallows {url}",
            )
        return None

    def _read_robots(self, origin: str) -> tuple[RobotFileParser | None, PageFailure | None]:
        robots_url = f"{origin}/robots.txt"
        current = robots_url
        visited = {robots_url}
        for _ in range(4):
            response_or_failure = self._get(
                current, max_bytes=DEFAULT_MAX_ROBOTS_BYTES, accept="text/plain"
            )
            if isinstance(response_or_failure, PageFailure):
                return None, PageFailure(
                    SavingsReasonCode.ROBOTS_DISALLOWED.value,
                    f"robots.txt unavailable: {response_or_failure.detail}",
                )
            response, content = response_or_failure
            status = response.status_code
            if status in _REDIRECT_STATUSES:
                location = response.headers.get("location")
                if not location:
                    return None, PageFailure(
                        SavingsReasonCode.ROBOTS_DISALLOWED.value,
                        "robots.txt redirect has no Location",
                    )
                target = urljoin(current, location)
                if (
                    target in visited
                    or urlsplit(target).netloc.lower() != urlsplit(origin).netloc.lower()
                ):
                    return None, PageFailure(
                        SavingsReasonCode.ROBOTS_DISALLOWED.value,
                        "robots.txt redirect is invalid",
                    )
                visited.add(target)
                current = target
                continue
            if status in (404, 410):
                return None, None
            if status != 200:
                return None, PageFailure(
                    SavingsReasonCode.ROBOTS_DISALLOWED.value,
                    f"robots.txt returned HTTP {status}",
                )
            parser = RobotFileParser()
            parser.parse(content.decode("utf-8", errors="replace").splitlines())
            return parser, None
        return None, PageFailure(
            SavingsReasonCode.ROBOTS_DISALLOWED.value,
            "robots.txt redirect chain is too long",
        )

    def fetch_pass(
        self, requests: Mapping[str, PageRequest], pass_number: int
    ) -> dict[str, PageResult]:
        results: dict[str, PageResult] = {}
        for url, request in requests.items():
            cached_failure = self._terminal_failures.get(url)
            if cached_failure is not None:
                results[url] = cached_failure
                continue
            result = self._fetch_one(request)
            if isinstance(result, PageFailure) and result.code in {
                SavingsReasonCode.BLOCKED.value,
                SavingsReasonCode.ROBOTS_DISALLOWED.value,
                SavingsReasonCode.REDIRECT_OUTSIDE.value,
                SavingsReasonCode.REDIRECT_LOOP.value,
                SavingsReasonCode.TOO_LARGE.value,
            }:
                self._terminal_failures[url] = result
            results[url] = result
        return results

    def _fetch_one(self, request: PageRequest) -> PageResult:
        current = request.url
        visited = {current}
        redirects = 0
        while True:
            if not is_official_url(current, request.official_domains):
                code = (
                    SavingsReasonCode.OFFICIAL_DOMAIN.value
                    if current == request.url
                    else SavingsReasonCode.REDIRECT_OUTSIDE.value
                )
                return PageFailure(code, "URL is not an official https URL")
            robots_failure = self._robots_allowed(current)
            if robots_failure is not None:
                return robots_failure
            outcome = self._get(current, max_bytes=self._max_page_bytes)
            if isinstance(outcome, PageFailure):
                return outcome
            response, content = outcome
            status = response.status_code
            if status in _REDIRECT_STATUSES:
                location = response.headers.get("location")
                if not location:
                    return PageFailure(
                        SavingsReasonCode.HTTP_ERROR.value,
                        "redirect has no Location header",
                    )
                target = urljoin(current, location)
                if target in visited:
                    return PageFailure(
                        SavingsReasonCode.REDIRECT_LOOP.value,
                        "redirect chain contains a loop",
                    )
                if not is_official_url(target, request.official_domains):
                    return PageFailure(
                        SavingsReasonCode.REDIRECT_OUTSIDE.value,
                        "redirect target is outside official domains",
                    )
                if redirects >= self._max_redirects:
                    return PageFailure(
                        SavingsReasonCode.REDIRECT_LOOP.value,
                        "redirect chain exceeds the hop limit",
                    )
                visited.add(target)
                redirects += 1
                current = target
                continue
            if status in (401, 403, 429):
                return PageFailure(SavingsReasonCode.BLOCKED.value, f"HTTP {status}")
            if 500 <= status <= 599:
                return PageFailure(SavingsReasonCode.UNREACHABLE.value, f"HTTP {status}")
            if status != 200:
                return PageFailure(SavingsReasonCode.HTTP_ERROR.value, f"HTTP {status}")
            if looks_like_challenge(response.headers, content):
                return PageFailure(SavingsReasonCode.BLOCKED.value, "challenge page detected")
            try:
                decoded = decode_content(content, request.format)
            except Exception as error:
                return PageFailure(
                    SavingsReasonCode.INVALID_CONTENT.value,
                    f"could not decode {_format_name(request.format)}: {type(error).__name__}",
                )
            return FetchedPage(
                requested_url=request.url,
                final_url=current,
                text=decoded.text,
                sha256=sha256(content).hexdigest(),
                links=decoded.links,
                scripts=decoded.scripts,
            )


class SavedPagesReader:
    """Offline reader: JSON map from URL to saved local file."""

    def __init__(self, map_path: Path) -> None:
        try:
            raw = json.loads(map_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise SavingsRatesError(f"saved-pages map could not be read: {error}") from None
        if not isinstance(raw, dict):
            raise SavingsRatesError("saved-pages map must be a JSON object")
        base = map_path.parent
        self._paths: dict[str, Path] = {}
        for url, value in raw.items():
            if not isinstance(url, str) or not isinstance(value, str):
                raise SavingsRatesError("saved-pages map must map URL strings to file paths")
            path = Path(value)
            self._paths[url] = path if path.is_absolute() else base / path

    def fetch_pass(
        self, requests: Mapping[str, PageRequest], pass_number: int
    ) -> dict[str, PageResult]:
        results: dict[str, PageResult] = {}
        for url, request in requests.items():
            path = self._paths.get(url)
            if path is None:
                results[url] = PageFailure(
                    SavingsReasonCode.UNREACHABLE.value,
                    "URL is absent from the saved-pages map",
                )
                continue
            try:
                content = path.read_bytes()
            except OSError:
                results[url] = PageFailure(
                    SavingsReasonCode.UNREACHABLE.value,
                    "saved page file could not be read",
                )
                continue
            try:
                decoded = decode_content(content, request.format)
            except Exception as error:
                results[url] = PageFailure(
                    SavingsReasonCode.INVALID_CONTENT.value,
                    f"could not decode {_format_name(request.format)}: {type(error).__name__}",
                )
                continue
            results[url] = FetchedPage(
                requested_url=url,
                final_url=url,
                text=decoded.text,
                sha256=sha256(content).hexdigest(),
                links=decoded.links,
                scripts=decoded.scripts,
            )
        return results


def build_page_requests(document: SavingsRatesDocument) -> dict[str, PageRequest]:
    requests: dict[str, PageRequest] = {}
    institutions = {item.id: item for item in document.institutions}
    for product in document.products:
        institution = institutions[product.institution_id]
        if institution.link_only or product.link_only:
            continue
        _add_page_request(
            requests,
            product.source_url,
            product.format,
            institution.official_domains,
            product,
        )
        if product.cross_check is not None:
            _add_page_request(
                requests,
                product.cross_check.url,
                product.cross_check.format,
                institution.official_domains,
                product,
            )
    return requests


def _add_page_request(
    requests: dict[str, PageRequest],
    url: str,
    page_format: SavingsSourceFormat,
    domains: tuple[str, ...],
    product: SavingsProduct,
) -> None:
    existing = requests.get(url)
    if existing is None:
        requests[url] = PageRequest(url=url, format=page_format, official_domains=domains)
        return
    if existing.format is not page_format:
        raise SavingsRatesError(
            f"URL {url} is configured with two formats for product {product.id}"
        )


@dataclass(frozen=True)
class SavingsRatesRun:
    generated: date
    evaluations: Mapping[str, ProductEvaluation]
    state: SavingsState
    document: SavingsRatesDocument
    payload: dict[str, object]


def decimal_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")


def _check_scripts(
    reader: PageReader,
    document: SavingsRatesDocument,
    results: Mapping[str, PageResult],
    pass_number: int,
) -> dict[str, PageFailure | None]:
    """For each script_document product, whether this reading's script names it.

    Script bodies live only inside this function: they can hold third-party keys,
    so they are never returned, stored, or printed.
    """
    institutions = {item.id: item for item in document.institutions}
    checks: dict[str, PageFailure | None] = {}
    requests: dict[str, PageRequest] = {}
    wanted: list[tuple[str, str, str, tuple[str, ...]]] = []
    for product in document.products:
        institution = institutions[product.institution_id]
        if institution.link_only or product.link_only or product.script_document is None:
            continue
        source = results.get(product.source_url)
        if not isinstance(source, FetchedPage):
            continue
        domains = institution.official_domains + institution.official_asset_domains
        found = resolve_script_src(source, product.script_document.script_pattern, domains)
        if isinstance(found, PageFailure):
            checks[product.id] = found
            continue
        wanted.append((product.id, found, product.script_document.url, domains))
        requests[found] = PageRequest(url=found, format=None, official_domains=domains)
    scripts = reader.fetch_pass(requests, pass_number) if requests else {}
    for product_id, script_url, document_url, domains in wanted:
        script = scripts.get(script_url)
        failure: PageFailure | None = None
        if script is None:
            failure = PageFailure(SavingsReasonCode.UNREACHABLE.value, "script was not read")
        elif isinstance(script, PageFailure):
            failure = script
        elif not is_official_url(script.final_url, domains):
            failure = PageFailure(
                SavingsReasonCode.OFFICIAL_DOMAIN.value,
                "script ended outside official or declared asset domains",
            )
        elif not script_names_document(script.text, document_url):
            failure = PageFailure(
                SavingsReasonCode.SCRIPT_DOCUMENT.value,
                "script does not name the configured document",
            )
        checks[product_id] = failure
    return checks


def _fetch_pass_with_discovery(
    reader: PageReader,
    document: SavingsRatesDocument,
    requests: Mapping[str, PageRequest],
    pass_number: int,
) -> tuple[dict[str, PageResult], dict[str, PageFailure | None]]:
    results = dict(reader.fetch_pass(requests, pass_number))
    institutions = {item.id: item for item in document.institutions}
    discovered: dict[str, PageRequest] = {}
    for product in document.products:
        institution = institutions[product.institution_id]
        if institution.link_only or product.link_only or product.discover_link is None:
            continue
        result = results.get(product.source_url)
        if not isinstance(result, FetchedPage):
            continue
        found = resolve_discover_link(
            result,
            product.discover_link.pattern,
            institution.official_domains,
            institution.official_asset_domains,
        )
        if found.status != "ok" or found.url is None:
            continue
        if found.url in results or found.url in discovered:
            continue
        discovered[found.url] = PageRequest(
            url=found.url,
            format=format_from_url(found.url),
            official_domains=_discovered_document_domains(
                institution.official_domains,
                institution.official_asset_domains,
                found.url,
            ),
        )
    script_checks = _check_scripts(reader, document, results, pass_number)
    for product in document.products:
        script_document = product.script_document
        # A missing entry means the source page failed; only a passed check reads on.
        if script_document is None or script_checks.get(product.id, False) is not None:
            continue
        url = script_document.url
        if url in results:
            continue
        discovered[url] = PageRequest(
            url=url,
            format=format_from_url(url),
            official_domains=institutions[product.institution_id].official_asset_domains,
        )
    if discovered:
        results.update(reader.fetch_pass(discovered, pass_number))
    return results, script_checks


def fetch_savings_rates_pages(
    document: SavingsRatesDocument,
    reader: PageReader,
    *,
    pass_number: int = 1,
) -> tuple[dict[str, PageResult], dict[str, PageFailure | None]]:
    """Fetch the configured pages and documents once for review, with script checks."""
    requests = build_page_requests(document)
    return _fetch_pass_with_discovery(reader, document, requests, pass_number)


def run_savings_rates(
    document: SavingsRatesDocument,
    reader: PageReader,
    previous_state: SavingsState,
    previous_state_unreadable: bool,
    generated: date,
) -> SavingsRatesRun:
    requests = build_page_requests(document)
    readings: dict[str, tuple[PageResult, PageResult]] = {}
    script_checks: tuple[dict[str, PageFailure | None], ...] = ({}, {})
    if requests:
        pass1, checks1 = _fetch_pass_with_discovery(reader, document, requests, 1)
        pass2, checks2 = _fetch_pass_with_discovery(reader, document, requests, 2)
        script_checks = (checks1, checks2)
        for url in set(requests) | set(pass1) | set(pass2):
            first = pass1.get(
                url, PageFailure(SavingsReasonCode.UNREACHABLE.value, "page was not read")
            )
            second = pass2.get(
                url, PageFailure(SavingsReasonCode.UNREACHABLE.value, "page was not read")
            )
            readings[url] = (first, second)
    evaluations, next_state = evaluate_document(
        document,
        readings,
        readings,
        previous_state,
        generated,
        previous_state_unreadable=previous_state_unreadable,
        script_checks=script_checks,
    )
    payload = build_rates_payload(document, evaluations, generated)
    return SavingsRatesRun(
        generated=generated,
        evaluations=evaluations,
        state=next_state,
        document=document,
        payload=payload,
    )


def build_rates_payload(
    document: SavingsRatesDocument,
    evaluations: Mapping[str, ProductEvaluation],
    generated: date,
) -> dict[str, object]:
    institutions = {item.id: item for item in document.institutions}
    products = {item.id: item for item in document.products}
    published: list[dict[str, object]] = []
    solo_enlace: list[dict[str, object]] = []
    for configured in document.products:
        evaluation = evaluations[configured.id]
        institution = institutions[configured.institution_id]
        product = products[configured.id]
        if evaluation.status is SavingsRateStatus.PUBLISHED:
            published.append(
                {
                    "id": product.id,
                    "institucion": institution.name,
                    "tipo": institution.kind.value,
                    "producto": product.name,
                    "tasa_anual_pct": decimal_text(evaluation.rate),
                    "tipo_tasa": product.rate_kind.value,
                    "plazo_dias": product.term_days,
                    "condiciones": product.conditions,
                    "monto_minimo_mxn": decimal_text(product.min_amount),
                    "monto_maximo_mxn": decimal_text(product.max_amount),
                    "gat_nominal_pct": decimal_text(evaluation.gat_nominal),
                    "url": product.source_url,
                    "leida_el": evaluation.reading_date.isoformat()
                    if evaluation.reading_date is not None
                    else None,
                    "vence_el": evaluation.expiry.isoformat()
                    if evaluation.expiry is not None
                    else None,
                    "cita": evaluation.quote,
                }
            )
        else:
            reasons = list(evaluation.reason_codes) or [evaluation.status.value]
            solo_enlace.append(
                {
                    "institucion": institution.name,
                    "producto": product.name,
                    "url": product.source_url,
                    "motivo": ",".join(reasons),
                }
            )
    return {"generado": generated.isoformat(), "tasas": published, "solo_enlace": solo_enlace}


def load_state_file(path: Path, today: date | None = None) -> tuple[SavingsState, str | None]:
    if not path.is_file():
        return SavingsState(), f"previous state file not found: {path}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return parse_previous_state(raw, today), None
    except (OSError, json.JSONDecodeError, ValueError) as error:
        return SavingsState(), f"previous state is corrupt: {error}"


def state_json(state: SavingsState) -> str:
    return json.dumps(state_to_dict(state), ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def reading_json(
    document: SavingsRatesDocument,
    evaluations: Mapping[str, ProductEvaluation],
    generated: date,
) -> str:
    institutions = {item.id: item for item in document.institutions}
    products = [
        (
            product.id,
            institutions[product.institution_id].name,
            product.name,
            product.source_url,
        )
        for product in document.products
    ]
    snapshot = snapshot_from_evaluations(products=products, evaluations=evaluations)
    payload = reading_to_dict(generated.isoformat(), snapshot)
    return json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def format_report(
    document: SavingsRatesDocument, evaluations: Mapping[str, ProductEvaluation]
) -> str:
    institutions = {item.id: item for item in document.institutions}
    lines = ["Institution | Product | Status | Reason"]
    status_counts: dict[str, int] = {}
    reason_counts: dict[str, int] = {}
    for product in document.products:
        evaluation = evaluations[product.id]
        institution = institutions[product.institution_id]
        reasons = ",".join(evaluation.reason_codes) if evaluation.reason_codes else "-"
        detail = public_detail(evaluation)
        if detail:
            reasons = f"{reasons} ({detail})"
        lines.append(f"{institution.name} | {product.name} | {evaluation.status.value} | {reasons}")
        status_counts[evaluation.status.value] = status_counts.get(evaluation.status.value, 0) + 1
        for code in evaluation.reason_codes:
            reason_counts[code] = reason_counts.get(code, 0) + 1
    lines.append("")
    lines.append("Status counts:")
    for status in ("published", "hidden", "held"):
        lines.append(f"  {status}: {status_counts.get(status, 0)}")
    lines.append("Reason counts:")
    for code in sorted(reason_counts):
        lines.append(f"  {code}: {reason_counts[code]}")
    return "\n".join(lines)
