"""Pure rules for automatically published savings rates.

All money and rate arithmetic uses exact :class:`~decimal.Decimal`.  No rule here
performs network, filesystem, or database I/O; ingestion supplies fetched page
texts and the previous state, and this module returns the decision.
"""

from __future__ import annotations

import html
import json
import re
import unicodedata
from bisect import bisect_right
from calendar import monthrange
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from enum import StrEnum
from hashlib import sha256
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from mx_bank_monitor.config.savings_models import (
    SavingsCompounding,
    SavingsInstitution,
    SavingsProduct,
    SavingsRatesDocument,
    parse_spanish_date,
)

GAT_TOLERANCE_PERCENTAGE_POINTS = Decimal("0.005")
IMPLIED_INFLATION_MIN = Decimal("0.02")
IMPLIED_INFLATION_MAX = Decimal("0.08")
PLAUSIBLE_RATE_MIN_EXCLUSIVE = Decimal("0")
PLAUSIBLE_RATE_MAX_INCLUSIVE = Decimal("20")
LARGE_CHANGE_PERCENTAGE_POINTS = Decimal("1")
LARGE_CHANGE_RELATIVE = Decimal("0.20")
FRESHNESS_DAYS = 10
MAX_QUOTE_LENGTH = 600
# Mexico abolished daylight saving time in 2022; Mexico City is UTC-6 all year.
MEXICO_CITY_TZ = timezone(timedelta(hours=-6), "America/Mexico_City")


def mexico_city_date(instant: datetime) -> date:
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("instant must be timezone-aware")
    return instant.astimezone(MEXICO_CITY_TZ).date()


class SavingsRateStatus(StrEnum):
    PUBLISHED = "published"
    HIDDEN = "hidden"
    HELD = "held"


class SavingsReasonCode(StrEnum):
    OFFICIAL_DOMAIN = "official_domain"
    QUOTE_FOUND = "quote_found"
    IN_FORCE = "in_force"
    CONTEXT_CHANGED = "context_changed"
    WARNING_TEXT = "warning_text"
    GAT_MATCHES = "gat_matches"
    CONFIRMED_BY_SECOND_METHOD = "confirmed_by_second_method"
    TWO_READINGS = "two_readings"
    PLAUSIBLE = "plausible"
    LARGE_CHANGE = "large_change"
    FRESHNESS = "freshness"
    LINK_ONLY = "link_only"
    UNREACHABLE = "unreachable"
    BLOCKED = "blocked"
    ROBOTS_DISALLOWED = "robots_disallowed"
    REDIRECT_OUTSIDE = "redirect_outside_official_domain"
    REDIRECT_LOOP = "redirect_loop"
    TOO_LARGE = "too_large"
    INVALID_CONTENT = "invalid_content"
    HTTP_ERROR = "http_error"
    PREVIOUS_STATE_UNREADABLE = "previous_state_unreadable"
    SCRIPT_DOCUMENT = "script_document"


# Reader failures caused by an unreachable or blocked site keep a previously
# published value until freshness expires, only when the previous result was
# published and not withdrawn.  Every other failure hides at once.
UNREACHABLE_CODES = frozenset(
    {SavingsReasonCode.UNREACHABLE.value, SavingsReasonCode.BLOCKED.value}
)


class _VisibleTextParser(HTMLParser):
    _SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "del", "s", "strike"})
    _VOID_TAGS = frozenset(
        {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "param",
            "source",
            "track",
            "wbr",
        }
    )
    _BLOCK_TAGS = frozenset(
        {
            "address",
            "article",
            "aside",
            "blockquote",
            "br",
            "dd",
            "div",
            "dl",
            "dt",
            "fieldset",
            "figcaption",
            "figure",
            "footer",
            "form",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "header",
            "hr",
            "li",
            "main",
            "nav",
            "ol",
            "p",
            "pre",
            "section",
            "table",
            "tbody",
            "td",
            "tfoot",
            "th",
            "thead",
            "tr",
            "ul",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._stack: list[tuple[str, bool]] = []
        self._parts: list[str] = []
        self._links: list[str] = []
        self._scripts: list[str] = []
        self._title_parts: list[str] = []
        self._in_title = False
        self._next_data_parts: list[str] = []
        self._capturing_next_data = False

    def _hidden_now(self) -> bool:
        return bool(self._stack and self._stack[-1][1])

    @staticmethod
    def _has_hidden_attribute(tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        if tag in {"del", "s", "strike"}:
            return True
        for name, value in attrs:
            name_lower = name.lower()
            if name_lower == "hidden":
                return True
            if name_lower == "aria-hidden" and (value or "").strip().casefold() == "true":
                return True
            if name_lower == "style" and value:
                style = value.casefold().replace("!", " ")
                if re.search(r"(?:^|;)\s*display\s*:\s*none(?:\s|;|$)", style):
                    return True
                if re.search(r"(?:^|;)\s*visibility\s*:\s*hidden(?:\s|;|$)", style):
                    return True
        return False

    def _collect_script_src(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # <template> and <noscript> content is inert: those scripts never run.
        if tag != "script" or any(name in {"template", "noscript"} for name, _ in self._stack):
            return
        for name, value in attrs:
            if name.lower() == "src" and value is not None:
                self._scripts.append(value)
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        self._collect_script_src(tag_lower, attrs)
        parent_hidden = self._hidden_now()
        hidden_here = self._has_hidden_attribute(tag_lower, attrs)
        skip_tag = tag_lower in self._SKIP_TAGS
        hidden = parent_hidden or hidden_here or skip_tag
        is_next_data = (
            tag_lower == "script"
            and not parent_hidden
            and not hidden_here
            and any(name.lower() == "id" and value == "__NEXT_DATA__" for name, value in attrs)
        )
        if is_next_data:
            self._capturing_next_data = True
        if tag_lower not in self._VOID_TAGS:
            self._stack.append((tag_lower, hidden))
        if tag_lower == "title" and not hidden:
            self._in_title = True
        if not hidden:
            if tag_lower in self._BLOCK_TAGS:
                self._parts.append(" ")
            for name, value in attrs:
                if name.lower() == "href" and value is not None:
                    self._links.append(value)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        self._collect_script_src(tag_lower, attrs)
        if (
            self._hidden_now()
            or tag_lower in self._SKIP_TAGS
            or self._has_hidden_attribute(tag_lower, attrs)
        ):
            return
        if tag_lower in self._BLOCK_TAGS:
            self._parts.append(" ")
        for name, value in attrs:
            if name.lower() == "href" and value is not None:
                self._links.append(value)

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower == "script" and self._capturing_next_data:
            self._capturing_next_data = False
        if tag_lower in self._VOID_TAGS:
            return
        was_visible = not self._hidden_now()
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag_lower:
                del self._stack[index:]
                break
        if tag_lower == "title":
            self._in_title = False
        if was_visible and tag_lower in self._BLOCK_TAGS:
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._capturing_next_data:
            self._next_data_parts.append(data)
        if self._in_title and not self._hidden_now():
            self._title_parts.append(data)
        if not self._hidden_now():
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)

    def links(self) -> tuple[str, ...]:
        return tuple(self._links)

    def scripts(self) -> tuple[str, ...]:
        return tuple(self._scripts)

    def title(self) -> str:
        return "".join(self._title_parts)

    def next_data_text(self) -> str:
        return "".join(self._next_data_parts)


def normalize_text(raw: str) -> str:
    """NFC normalize and collapse all whitespace to one space."""
    return " ".join(unicodedata.normalize("NFC", raw).split())


# ---------------------------------------------------------------------------
# Structural context fingerprints

CONTEXT_WINDOW_CHARS = 300

_SKELETON_MONTH_WORDS = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "setiembre",
    "octubre",
    "noviembre",
    "diciembre",
    "sept",
    "set",
    "sep",
    "ene",
    "feb",
    "mar",
    "abr",
    "may",
    "jun",
    "jul",
    "ago",
    "oct",
    "nov",
    "dic",
)
_SKELETON_MONTH_ALT = "|".join(
    sorted((re.escape(item) for item in _SKELETON_MONTH_WORDS), key=len, reverse=True)
)
_SKELETON_TOKEN_RE = re.compile(
    r"(?P<number>\d(?:[\d.,]*\d)?)"
    r"|(?P<month>\b(?:" + _SKELETON_MONTH_ALT + r")\b\.?)"
    r"|(?P<de>\bde(?:l)?\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _SkeletonSegment:
    raw_start: int
    raw_end: int
    sk_start: int
    sk_end: int
    atomic: bool


@dataclass(frozen=True)
class _SkeletonPage:
    text: str
    skeleton: str
    segments: tuple[_SkeletonSegment, ...]
    raw_starts: tuple[int, ...]

    @classmethod
    def build(cls, raw: str) -> _SkeletonPage:
        text = normalize_text(raw)
        tokens = list(_SKELETON_TOKEN_RE.finditer(text))
        replaced_months: set[int] = set()
        for index, token in enumerate(tokens):
            if token.lastgroup != "month":
                continue
            adjacent = False
            if index > 0:
                previous = tokens[index - 1]
                if previous.lastgroup in {"number", "de"} and (
                    text[previous.end() : token.start()].strip() == ""
                ):
                    adjacent = True
            if not adjacent and index + 1 < len(tokens):
                following = tokens[index + 1]
                if following.lastgroup in {"number", "de"} and (
                    text[token.end() : following.start()].strip() == ""
                ):
                    adjacent = True
            if adjacent:
                replaced_months.add(index)
        replacements = [
            (index, token)
            for index, token in enumerate(tokens)
            if token.lastgroup == "number"
            or (token.lastgroup == "month" and index in replaced_months)
        ]
        output: list[str] = []
        segments: list[_SkeletonSegment] = []
        sk_length = 0

        def add_plain(start: int, end: int) -> None:
            nonlocal sk_length
            if end <= start:
                return
            chunk = text[start:end]
            folded = chunk.casefold()
            if len(folded) == len(chunk):
                segments.append(
                    _SkeletonSegment(start, end, sk_length, sk_length + len(folded), False)
                )
                output.append(folded)
                sk_length += len(folded)
                return
            position = start
            for character in chunk:
                folded_character = character.casefold()
                segments.append(
                    _SkeletonSegment(
                        position,
                        position + 1,
                        sk_length,
                        sk_length + len(folded_character),
                        len(folded_character) != 1,
                    )
                )
                output.append(folded_character)
                sk_length += len(folded_character)
                position += 1

        cursor = 0
        for _, token in replacements:
            add_plain(cursor, token.start())
            replacement = "#" if token.lastgroup == "number" else "M"
            segments.append(
                _SkeletonSegment(
                    token.start(),
                    token.end(),
                    sk_length,
                    sk_length + 1,
                    True,
                )
            )
            output.append(replacement)
            sk_length += 1
            cursor = token.end()
        add_plain(cursor, len(text))
        return cls(
            text=text,
            skeleton="".join(output),
            segments=tuple(segments),
            raw_starts=tuple(segment.raw_start for segment in segments),
        )

    def _segment_at(self, raw_index: int) -> _SkeletonSegment | None:
        if not self.segments:
            return None
        position = bisect_right(self.raw_starts, raw_index) - 1
        if position < 0:
            return None
        return self.segments[position]

    def skel_start_for_raw(self, raw_index: int) -> int:
        if raw_index <= 0 or not self.segments:
            return 0
        if raw_index >= len(self.text):
            return len(self.skeleton)
        segment = self._segment_at(raw_index)
        if segment is None:
            return 0
        if segment.atomic:
            return segment.sk_start
        return segment.sk_start + (raw_index - segment.raw_start)

    def skel_end_for_raw(self, raw_index: int) -> int:
        if raw_index <= 0 or not self.segments:
            return 0
        if raw_index >= len(self.text):
            return len(self.skeleton)
        segment = self._segment_at(raw_index)
        if segment is None:
            return 0
        if segment.atomic:
            return segment.sk_start if raw_index == segment.raw_start else segment.sk_end
        return segment.sk_start + (raw_index - segment.raw_start)

    def window(self, start: int, end: int, guard_until: str | None) -> str:
        if not self.skeleton:
            return ""
        match_start = self.skel_start_for_raw(start)
        match_end = self.skel_end_for_raw(end)
        left = max(0, match_start - CONTEXT_WINDOW_CHARS)
        right = min(len(self.skeleton), match_end + CONTEXT_WINDOW_CHARS)
        if guard_until is not None:
            next_boundary = self.text.find(guard_until, end)
            if next_boundary != -1:
                right = min(right, self.skel_end_for_raw(next_boundary))
            if self.text.startswith(guard_until, start):
                before = start
            else:
                before = self.text.rfind(guard_until, 0, start)
            if before != -1:
                left = max(left, self.skel_start_for_raw(before))
        left = min(left, match_start)
        right = max(right, match_end)
        if (
            0 < left < len(self.skeleton)
            and self.skeleton[left - 1] != " "
            and self.skeleton[left] != " "
        ):
            space = self.skeleton.find(" ", left, match_start)
            if space != -1:
                left = space + 1
        if (
            0 < right < len(self.skeleton)
            and self.skeleton[right - 1] != " "
            and self.skeleton[right] != " "
        ):
            space = self.skeleton.rfind(" ", match_end, right)
            if space != -1:
                right = space
        return self.skeleton[left:right].strip()


def skeleton_text(text: str) -> str:
    """Return the normalized context skeleton used by structural fingerprints."""
    return _SkeletonPage.build(text).skeleton


def _passage_context_on_page(
    page: _SkeletonPage, pattern: str, guard_until: str | None
) -> tuple[str | None, tuple[str, ...]]:
    windows = tuple(
        page.window(match.start(), match.end(), guard_until)
        for match in re.finditer(pattern, page.text)
    )
    if not windows:
        return None, ()
    digest = sha256("\x1f".join(windows).encode("utf-8")).hexdigest()
    return digest, windows


def context_windows_for_passage(
    text: str, pattern: str, guard_until: str | None = None
) -> tuple[str, ...]:
    """Return the skeleton windows for every match of one evidence passage."""
    page = _SkeletonPage.build(text)
    _, windows = _passage_context_on_page(page, pattern, guard_until)
    return windows


def context_fingerprint_for_passage(
    text: str, pattern: str, guard_until: str | None = None
) -> str | None:
    """Return one SHA-256 fingerprint for every match of one evidence passage."""
    page = _SkeletonPage.build(text)
    fingerprint, _ = _passage_context_on_page(page, pattern, guard_until)
    return fingerprint


@dataclass(frozen=True)
class ContextPassageReport:
    key: str
    fingerprint: str | None
    windows: tuple[str, ...]


def inspect_product_context(
    product: SavingsProduct,
    page_text: str | None,
    *,
    cross_page_text: str | None = None,
) -> tuple[ContextPassageReport, ...]:
    """Report current fingerprints and skeleton windows for every passage."""
    if product.pattern is None:
        return ()
    page = _SkeletonPage.build(page_text) if page_text is not None else None
    cross_page = (
        _SkeletonPage.build(cross_page_text) if cross_page_text is not None else None
    )
    reports: list[ContextPassageReport] = []

    def add(key: str, pattern: str, source_page: _SkeletonPage | None) -> None:
        if source_page is None:
            reports.append(ContextPassageReport(key, None, ()))
            return
        fingerprint, windows = _passage_context_on_page(
            source_page, pattern, product.guard_until
        )
        reports.append(ContextPassageReport(key, fingerprint, windows))

    add("pattern", product.pattern, page)
    if product.gat_pattern is not None:
        add("gat_pattern", product.gat_pattern, page)
    for index, pattern in enumerate(product.requires):
        add(f"requires[{index}]", pattern, page)
    if product.cross_check is not None:
        add("cross_check", product.cross_check.pattern, cross_page)
    if product.valid_until_pattern is not None:
        add("valid_until", product.valid_until_pattern, page)
    return tuple(reports)


_ContextSpec = tuple[str, str, str | None]


def _context_specs_for_product(
    product: SavingsProduct,
) -> tuple[tuple[_ContextSpec, ...], _ContextSpec | None]:
    fingerprints = product.context_fingerprints
    if product.pattern is None:
        return (), None
    if fingerprints is None:
        return (("context_fingerprints", "", None),), None
    primary: list[_ContextSpec] = [
        ("pattern", product.pattern, fingerprints.pattern)
    ]
    if product.gat_pattern is not None:
        primary.append(
            ("gat_pattern", product.gat_pattern, fingerprints.gat_pattern)
        )
    for index, pattern in enumerate(product.requires):
        expected = (
            fingerprints.requires[index]
            if index < len(fingerprints.requires)
            else None
        )
        primary.append((f"requires[{index}]", pattern, expected))
    if product.valid_until_pattern is not None:
        primary.append(
            ("valid_until", product.valid_until_pattern, fingerprints.valid_until)
        )
    cross: _ContextSpec | None = None
    if product.cross_check is not None:
        cross = (
            "cross_check",
            product.cross_check.pattern,
            fingerprints.cross_check,
        )
    return tuple(primary), cross


def _check_context_specs(
    page: _SkeletonPage,
    specs: tuple[_ContextSpec, ...],
    guard_until: str | None,
) -> str | None:
    for label, pattern, expected in specs:
        if not pattern:
            return f"{label} is missing from configuration"
        actual, _ = _passage_context_on_page(page, pattern, guard_until)
        if actual is None:
            return f"{label} passage is missing from the page"
        if expected is None:
            return f"{label} fingerprint is missing from configuration"
        if actual != expected:
            return f"{label} context changed"
    return None


def _context_changed_detail(
    product: SavingsProduct,
    first_page: FetchedPage,
    second_page: FetchedPage,
    cross_pages: tuple[PageResult, ...] | None,
) -> str | None:
    if product.pattern is None:
        return None
    primary_specs, cross_spec = _context_specs_for_product(product)
    if primary_specs and primary_specs[0][0] == "context_fingerprints":
        return "context_fingerprints is missing from configuration"
    first_skeleton = _SkeletonPage.build(first_page.text)
    problem = _check_context_specs(first_skeleton, primary_specs, product.guard_until)
    if problem is not None:
        return f"first reading: {problem}"
    if second_page.text != first_page.text:
        second_skeleton = _SkeletonPage.build(second_page.text)
        problem = _check_context_specs(
            second_skeleton, primary_specs, product.guard_until
        )
        if problem is not None:
            return f"second reading: {problem}"
    if cross_spec is None:
        return None
    if product.cross_check is not None and cross_pages is None:
        if product.cross_check.url == product.source_url:
            cross_pages = (first_page, second_page)
        else:
            return "cross_check page is missing"
    if cross_pages is None or len(cross_pages) != 2:
        return "cross_check page is missing"
    fetched_cross: list[FetchedPage] = []
    for result in cross_pages:
        if not isinstance(result, FetchedPage):
            return "cross_check page is missing"
        fetched_cross.append(result)
    cross_first = _SkeletonPage.build(fetched_cross[0].text)
    problem = _check_context_specs(cross_first, (cross_spec,), product.guard_until)
    if problem is not None:
        return f"first cross_check reading: {problem}"
    if fetched_cross[1].text != fetched_cross[0].text:
        cross_second = _SkeletonPage.build(fetched_cross[1].text)
        problem = _check_context_specs(cross_second, (cross_spec,), product.guard_until)
        if problem is not None:
            return f"second cross_check reading: {problem}"
    return None


def _next_data_visible_text(payload: str) -> str:
    if not payload:
        return ""
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return ""
    parts: list[str] = []

    def walk(value: object) -> None:
        if isinstance(value, str):
            cleaned = re.sub(r"<[^>]+>", " ", html.unescape(value))
            if cleaned.strip():
                parts.append(cleaned)
        elif isinstance(value, dict):
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(data)
    return normalize_text(" ".join(parts))


def _embedded_next_data_text(raw: str) -> str:
    parser = _VisibleTextParser()
    parser.feed(raw)
    parser.close()
    return _next_data_visible_text(parser.next_data_text())


def visible_text_and_links_from_html(raw: str) -> tuple[str, tuple[str, ...]]:
    parser = _VisibleTextParser()
    parser.feed(raw)
    parser.close()
    return normalize_text(parser.text()), parser.links()


def html_title_and_visible_text(raw: str) -> tuple[str, str]:
    parser = _VisibleTextParser()
    parser.feed(raw)
    parser.close()
    return normalize_text(parser.title()), normalize_text(parser.text())


def page_text_and_links_from_html(raw: str) -> tuple[str, tuple[str, ...]]:
    text, links, _ = page_text_links_and_scripts_from_html(raw)
    return text, links


def page_text_links_and_scripts_from_html(
    raw: str,
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Visible page text plus text serialized in Next.js page data.

    The official Uala page carries its FAQ answers, including the maximum
    amount, in ``__NEXT_DATA__`` application/json rather than in rendered HTML.
    Only JSON string values are read; script/style code is never included.
    """
    parser = _VisibleTextParser()
    parser.feed(raw)
    parser.close()
    text = normalize_text(parser.text())
    embedded = _next_data_visible_text(parser.next_data_text())
    if embedded:
        text = normalize_text(f"{text} {embedded}")
    return text, parser.links(), parser.scripts()


def visible_text_from_html(raw: str) -> str:
    text, _ = visible_text_and_links_from_html(raw)
    return text


def is_official_url(url: str, official_domains: Iterable[str]) -> bool:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in official_domains)


def is_document_url(url: str) -> bool:
    path = urlsplit(url).path.lower()
    return path.endswith(".pdf") or path.endswith(".json")


def is_discovered_document_url(
    url: str,
    official_domains: Iterable[str],
    asset_domains: Iterable[str] = (),
) -> bool:
    if is_official_url(url, official_domains):
        return True
    return is_document_url(url) and is_official_url(url, asset_domains)


def _parse_decimal(value: str | None) -> Decimal | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"invalid decimal text: {value!r}") from None
    if not amount.is_finite():
        raise ValueError(f"non-finite decimal text: {value!r}")
    return amount


@dataclass(frozen=True)
class ExtractedValues:
    rate: Decimal
    gat_nominal: Decimal | None
    gat_real: Decimal | None
    quote: str
    span: tuple[int, int]
    quotes: tuple[str, ...] = ()


@dataclass(frozen=True)
class PatternExtraction:
    status: str  # ok | not_found | ambiguous | too_long | invalid_value
    values: ExtractedValues | None = None
    detail: str | None = None


@dataclass(frozen=True)
class GatExtraction:
    status: str  # ok | not_found | ambiguous | too_long | invalid_value
    gat_nominal: Decimal | None = None
    gat_real: Decimal | None = None
    quotes: tuple[str, ...] = ()
    detail: str | None = None


@dataclass(frozen=True)
class RequirementsExtraction:
    status: str  # ok | not_found | ambiguous | too_long
    quotes: tuple[str, ...] = ()
    detail: str | None = None


@dataclass(frozen=True)
class EvidenceExtraction:
    status: str
    values: ExtractedValues | None = None
    detail: str | None = None


@dataclass(frozen=True)
class DiscoveredLink:
    status: str  # ok | not_found | ambiguous
    url: str | None = None
    detail: str | None = None


def _signature(values: ExtractedValues) -> tuple[Decimal, Decimal | None, Decimal | None]:
    return (values.rate, values.gat_nominal, values.gat_real)


def extract_pattern(text: str, pattern: str) -> PatternExtraction:
    compiled = re.compile(pattern)
    candidates: list[ExtractedValues] = []
    for match in compiled.finditer(text):
        if len(match.group(0)) > MAX_QUOTE_LENGTH:
            return PatternExtraction(
                status="too_long",
                detail=f"matched passage exceeds {MAX_QUOTE_LENGTH} characters",
            )
        groups = match.groupdict()
        try:
            rate = _parse_decimal(groups.get("rate"))
            gat_nominal = _parse_decimal(groups.get("gat_nominal"))
            gat_real = _parse_decimal(groups.get("gat_real"))
        except ValueError as error:
            return PatternExtraction(status="invalid_value", detail=str(error))
        if rate is None:
            return PatternExtraction(status="invalid_value", detail="rate group is empty")
        candidates.append(
            ExtractedValues(
                rate=rate,
                gat_nominal=gat_nominal,
                gat_real=gat_real,
                quote=match.group(0),
                span=match.span(),
                quotes=(match.group(0),),
            )
        )
    if not candidates:
        return PatternExtraction(status="not_found")
    distinct = {_signature(item) for item in candidates}
    if len(distinct) > 1:
        return PatternExtraction(
            status="ambiguous",
            detail=f"pattern matched {len(distinct)} distinct rate values",
        )
    return PatternExtraction(status="ok", values=candidates[0])


def extract_gat_pattern(text: str, pattern: str) -> GatExtraction:
    compiled = re.compile(pattern)
    nominal_values: set[Decimal] = set()
    real_values: set[Decimal] = set()
    quotes: list[str] = []
    for match in compiled.finditer(text):
        if len(match.group(0)) > MAX_QUOTE_LENGTH:
            return GatExtraction(
                status="too_long",
                detail=f"matched passage exceeds {MAX_QUOTE_LENGTH} characters",
            )
        groups = match.groupdict()
        try:
            nominal = _parse_decimal(groups.get("gat_nominal"))
            real = _parse_decimal(groups.get("gat_real"))
        except ValueError as error:
            return GatExtraction(status="invalid_value", detail=str(error))
        if nominal is not None:
            nominal_values.add(nominal)
        if real is not None:
            real_values.add(real)
        if nominal is not None or real is not None:
            quotes.append(match.group(0))
    if len(nominal_values) > 1 or len(real_values) > 1:
        return GatExtraction(
            status="ambiguous",
            detail="gat_pattern matched 2 or more distinct GAT values",
        )
    if not nominal_values or not real_values:
        return GatExtraction(
            status="not_found",
            detail="gat_pattern did not match both gat_nominal and gat_real",
        )
    return GatExtraction(
        status="ok",
        gat_nominal=next(iter(nominal_values)),
        gat_real=next(iter(real_values)),
        quotes=tuple(dict.fromkeys(quotes)),
    )


def extract_requires(text: str, patterns: tuple[str, ...]) -> RequirementsExtraction:
    quotes: list[str] = []
    for index, pattern in enumerate(patterns):
        compiled = re.compile(pattern)
        matches = list(compiled.finditer(text))
        if not matches:
            return RequirementsExtraction(
                status="not_found",
                detail=f"required passage {index + 1} not found",
            )
        distinct = {match.group(0) for match in matches}
        if len(distinct) > 1:
            return RequirementsExtraction(
                status="ambiguous",
                detail=f"required passage {index + 1} matched 2 or more different passages",
            )
        quote = matches[0].group(0)
        if len(quote) > MAX_QUOTE_LENGTH:
            return RequirementsExtraction(
                status="too_long",
                detail=f"required passage {index + 1} exceeds {MAX_QUOTE_LENGTH} characters",
            )
        quotes.append(quote)
    return RequirementsExtraction(status="ok", quotes=tuple(quotes))


def extract_evidence(text: str, product: SavingsProduct) -> EvidenceExtraction:
    if product.pattern is None:
        return EvidenceExtraction("not_found", detail="no pattern configured")
    primary = extract_pattern(text, product.pattern)
    if primary.status != "ok" or primary.values is None:
        return EvidenceExtraction(primary.status, detail=primary.detail)
    values = primary.values
    quotes: list[str] = [values.quote]
    gat_nominal = values.gat_nominal
    gat_real = values.gat_real
    if product.gat_pattern is not None:
        gat = extract_gat_pattern(text, product.gat_pattern)
        if gat.status != "ok":
            return EvidenceExtraction(gat.status, detail=gat.detail)
        gat_nominal = gat.gat_nominal
        gat_real = gat.gat_real
        quotes.extend(gat.quotes)
    if product.requires:
        required = extract_requires(text, product.requires)
        if required.status != "ok":
            return EvidenceExtraction(required.status, detail=required.detail)
        quotes.extend(required.quotes)
    return EvidenceExtraction(
        "ok",
        ExtractedValues(
            rate=values.rate,
            gat_nominal=gat_nominal,
            gat_real=gat_real,
            quote=values.quote,
            span=values.span,
            quotes=tuple(dict.fromkeys(quotes)),
        ),
    )


_MONTH_NUMBERS = {
    "ene": 1,
    "feb": 2,
    "mar": 3,
    "abr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "ago": 8,
    "sep": 9,
    "set": 9,
    "oct": 10,
    "nov": 11,
    "dic": 12,
}
_WARNING_MONTH_NAMES = (
    "enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|"
    "octubre|noviembre|diciembre|sept|ene|feb|mar|abr|may|jun|jul|ago|sep|set|"
    "oct|nov|dic"
)
_WARNING_MONTH = r"(?:" + _WARNING_MONTH_NAMES + r")"
_WARNING_DATE = (
    r"(?:"
    r"\d{4}-\d{2}-\d{2}"
    r"|\d{1,2}\.\d{1,2}\.\d{2,4}"
    r"|\d{1,2}\s*[-/]\s*\d{1,2}(?:\s*[-/.]\s*\d{2,4})?"
    r"|(?:(?:\d{1,2})\s+(?:de\s+)?)?" + _WARNING_MONTH + r"\b\.?"
    r"(?:\s+(?:de\s+|del\s+)?\d{2,4})?"
    r")"
)
_WARNING_DATE_OR_DAY = r"(?:" + _WARNING_DATE + r"|\d{1,2})"

_RANGE_VALIDITY_RE = re.compile(
    r"\b(?:vigentes?|vigencia|v[aá]lid[oa]s?)\b\s*:?\s*de(?:l)?\s+"
    r"(?P<start>" + _WARNING_DATE_OR_DAY + r")\s+al\s+"
    r"(?P<end>" + _WARNING_DATE + r")",
    re.IGNORECASE,
)
_GENERIC_RANGE_RE = re.compile(
    r"\bdel\s+(?P<start>" + _WARNING_DATE_OR_DAY + r")\s+al\s+"
    r"(?P<end>" + _WARNING_DATE + r")",
    re.IGNORECASE,
)
_UNTIL_DATE_RE = re.compile(
    r"\bhasta\s+(?:el\s+)?(?:d[ií]a\s+)?(?P<date>" + _WARNING_DATE + r")",
    re.IGNORECASE,
)
_DIRECT_VALIDITY_RE = re.compile(
    r"\b(?:vigente[s]?|vigencia|v[aá]lid[oa]s?)\b\s*:?\s*(?:al|el)?\s*"
    r"(?:d[ií]a\s+)?(?P<date>" + _WARNING_DATE + r")",
    re.IGNORECASE,
)
_START_PARTIR_RE = re.compile(
    r"\ba\s+partir\s+de(?:l)?\s+(?:d[ií]a\s+)?(?P<date>" + _WARNING_DATE + r")",
    re.IGNORECASE,
)
_START_DESDE_RE = re.compile(
    r"\bdesde(?:\s+el)?\s+(?:d[ií]a\s+)?(?P<date>" + _WARNING_DATE + r")",
    re.IGNORECASE,
)
_START_INICIA_RE = re.compile(
    r"\binicia(?:n)?\s+(?:el\s+)?(?:d[ií]a\s+)?(?P<date>" + _WARNING_DATE + r")",
    re.IGNORECASE,
)
_START_VIGENTE_DEL_RE = re.compile(
    r"\b(?:vigentes?|v[aá]lid[oa]s?|vigencia)\b\s*:?\s*de(?:l)?\s+"
    r"(?:d[ií]a\s+)?(?P<date>" + _WARNING_DATE + r")",
    re.IGNORECASE,
)
_NUMBER_WORD = (
    r"(?:[0-9]+|un|uno|una|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|"
    r"once|doce|trece|catorce|quince|diecis[eé]is|diecisiete|dieciocho|"
    r"diecinueve|veinte|veinti[uú]n|veintid[oó]s|veintitr[eé]s|veinticuatro|"
    r"veinticinco|veintis[eé]is|veintisiete|veintiocho|veintinueve|treinta|"
    r"cuarenta|cincuenta|sesenta|setenta|ochenta|noventa|cien|ciento)"
)
_NEW_ROLE = (
    r"(?:usuari[oa]s?|client(?:es|e|as|a)|cuentas?|cuentahabient(?:es|e))"
)
_WARNING_TERM_RES = (
    re.compile(
        r"\btermin(?:ó|ad[oa]s?|ar[aá]|ar[oó]n|aron|aba|aban|a[n]?|e[n]?|ando)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bfinaliz(?:ó|ad[oa]s?|ar[aá]|ar[oó]n|aron|aba|aban)\b", re.IGNORECASE),
    re.compile(r"\bconclu(?:yó|y[oe]|id[oa]s?|ir[aá]|ir[oó]n|yeron|yendo)\b", re.IGNORECASE),
    re.compile(r"\bexpir(?:ó|ad[oa]s?|ar[aá]|ar[oó]n|aron|a|an|ando)\b", re.IGNORECASE),
    re.compile(r"\bvenci(?:ó|d[oa]s?|er[oa]n|era|eran|endo)\b", re.IGNORECASE),
    re.compile(r"\bcancelad[oa]s?\b", re.IGNORECASE),
    re.compile(r"\bdescontinuad[oa]s?\b", re.IGNORECASE),
    re.compile(
        r"\bsuspend(?:id[oa]s?|imos|emos|i[oó]|ieron|er[aá]n?|ero?n|e[n]?|iendo)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bya\s+no\s+(?:se\s+(?:ofrece|vende|comercializa)|(?:est[aá]\s+)?disponible|aplica)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bno\s+(?:est[aá]\s+)?vigentes?\b", re.IGNORECASE),
    re.compile(
        r"\bnuev[oa]s?\s+" + _NEW_ROLE + r"\b|\b" + _NEW_ROLE + r"\s+nuev[oa]s?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bprimer[ao]?\s+(?:inversi[oó]n|contrataci[oó]n|apertura)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bprimer\s+(?:d[ií]a|mes)\b", re.IGNORECASE),
    re.compile(
        r"\bprimer[oa]?s?\s+" + _NUMBER_WORD + r"\s+(?:d[ií]as?|mes(?:es)?)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bpor\s+" + _NUMBER_WORD + r"\s+mes(?:es)?\b", re.IGNORECASE),
    re.compile(r"\bbienvenid[oa]s?\b", re.IGNORECASE),
    re.compile(r"\bpor\s+tiempo\s+limitado\b", re.IGNORECASE),
    re.compile(r"\bagotad[oa]s?\b", re.IGNORECASE),
    re.compile(r"\bcaducad[oa]s?\b", re.IGNORECASE),
    re.compile(r"\bretirad[oa]s?\b", re.IGNORECASE),
    re.compile(r"\bfuera\s+de\s+vigencia\b", re.IGNORECASE),
    re.compile(r"\b(?:deja|dej[oó]|dejamos)\s+de\b", re.IGNORECASE),
    re.compile(r"\bnuev[oa]s?\s+ingresos?\b", re.IGNORECASE),
    re.compile(r"\bpor\s+primera\s+vez\b", re.IGNORECASE),
    re.compile(r"\bpr[oó]ximamente\b", re.IGNORECASE),
    re.compile(r"\bfin\s+de\s+" + _WARNING_MONTH + r"\b\.?", re.IGNORECASE),
    re.compile(r"\bs[oó]lo\s+por\s+hoy\b", re.IGNORECASE),
    re.compile(r"\bhasta\s+agotar\b", re.IGNORECASE),
    re.compile(
        r"\b(?:" + _NUMBER_WORD + r")\s+primer[oa]s?\s+mes(?:es)?\b",
        re.IGNORECASE,
    ),
)
_NO_DISPONIBLE_RE = re.compile(
    r"\bno\s+(?:est[aá]\s+)?disponibles?\b",
    re.IGNORECASE,
)
_WARNING_SUBJECT_RE = re.compile(
    r"\b(?:product\w*|tasas?|ofertas?|promoci[oó]n\w*)\b",
    re.IGNORECASE,
)
_SENTENCE_END_RE = re.compile(r"[.!?](?=\s|$)")
_ISO_WARNING_DATE_RE = re.compile(r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})")
_NUMERIC_WARNING_DATE_RE = re.compile(
    r"(?P<day>\d{1,2})\s*[-/.]\s*(?P<month>\d{1,2})"
    r"(?:\s*[-/.]\s*(?P<year>\d{4}|\d{2}))?"
)
_WRITTEN_WARNING_DATE_RE = re.compile(
    r"(?:(?P<day>\d{1,2})\s+(?:de\s+)?)?"
    r"(?P<month>" + _WARNING_MONTH_NAMES + r")\b\.?"
    r"(?:\s+(?:de\s+|del\s+)?(?P<year>\d{4}|\d{2}))?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _WarningDateParts:
    year: int | None
    month: int | None
    day: int | None


def _parse_warning_parts(raw: str) -> _WarningDateParts | None:
    text = raw.strip()
    match = _ISO_WARNING_DATE_RE.fullmatch(text)
    if match is not None:
        return _WarningDateParts(
            int(match["year"]), int(match["month"]), int(match["day"])
        )
    match = _NUMERIC_WARNING_DATE_RE.fullmatch(text)
    if match is not None:
        year_raw = match["year"]
        year = None
        if year_raw is not None:
            year = int(year_raw)
            if len(year_raw) == 2:
                year += 2000
        return _WarningDateParts(year, int(match["month"]), int(match["day"]))
    match = _WRITTEN_WARNING_DATE_RE.fullmatch(text)
    if match is not None:
        month_text = match["month"].lower()
        month = _MONTH_NUMBERS.get(month_text[:3])
        if month is None:
            return None
        year_raw = match["year"]
        year = None
        if year_raw is not None:
            year = int(year_raw)
            if len(year_raw) == 2:
                year += 2000
        day = int(match["day"]) if match["day"] is not None else None
        return _WarningDateParts(year, month, day)
    return None


def _warning_date_from_parts(
    parts: _WarningDateParts | None, *, end_of_month: bool
) -> date | None:
    if parts is None or parts.year is None or parts.month is None:
        return None
    try:
        if parts.day is None:
            day = monthrange(parts.year, parts.month)[1] if end_of_month else 1
        else:
            day = parts.day
        return date(parts.year, parts.month, day)
    except ValueError:
        return None


def _warning_date_span_overlaps(
    span: tuple[int, int], ranges: list[tuple[int, int]]
) -> bool:
    return any(span[0] < end and start < span[1] for start, end in ranges)


def _warning_sentence_around(text: str, position: int) -> str:
    start = 0
    for match in _SENTENCE_END_RE.finditer(text, 0, position):
        start = match.end()
    end = len(text)
    closing = _SENTENCE_END_RE.search(text, position)
    if closing is not None:
        end = closing.end()
    return text[start:end]


def _warning_is_expected(raw: str, product: SavingsProduct) -> bool:
    normalized = normalize_text(raw).casefold()
    return any(normalized == normalize_text(item).casefold() for item in product.expected_warnings)


def _window_warning(window: str, reading_date: date, product: SavingsProduct) -> str | None:
    def range_warning(match: re.Match[str]) -> str | None:
        start_raw = match.group("start").strip()
        if re.fullmatch(r"\d{1,2}", start_raw):
            start_parts: _WarningDateParts | None = _WarningDateParts(
                None, None, int(start_raw)
            )
        else:
            start_parts = _parse_warning_parts(start_raw)
        end_parts = _parse_warning_parts(match.group("end"))
        if start_parts is not None and end_parts is not None:
            start_month = start_parts.month if start_parts.month is not None else end_parts.month
            end_month = end_parts.month if end_parts.month is not None else start_parts.month
            start_year = start_parts.year if start_parts.year is not None else end_parts.year
            end_year = end_parts.year if end_parts.year is not None else start_parts.year
            start_parts = _WarningDateParts(start_year, start_month, start_parts.day)
            end_parts = _WarningDateParts(end_year, end_month, end_parts.day)
        start_date = _warning_date_from_parts(start_parts, end_of_month=False)
        end_date = _warning_date_from_parts(end_parts, end_of_month=True)
        if (
            start_date is None
            or end_date is None
            or start_date > end_date
            or start_date > reading_date
            or end_date < reading_date
        ):
            warning = normalize_text(match.group(0))
            if not _warning_is_expected(warning, product):
                return warning
        return None

    range_spans: list[tuple[int, int]] = []
    for match in _RANGE_VALIDITY_RE.finditer(window):
        range_spans.append(match.span())
        warning = range_warning(match)
        if warning is not None:
            return warning
    for match in _GENERIC_RANGE_RE.finditer(window):
        if _warning_date_span_overlaps(match.span(), range_spans):
            continue
        warning = range_warning(match)
        if warning is not None:
            return warning
    for pattern in (_UNTIL_DATE_RE, _DIRECT_VALIDITY_RE):
        for match in pattern.finditer(window):
            if _warning_date_span_overlaps(match.span(), range_spans):
                continue
            parsed = _warning_date_from_parts(
                _parse_warning_parts(match.group("date")), end_of_month=True
            )
            if parsed is None or parsed < reading_date:
                warning = normalize_text(match.group(0))
                if not _warning_is_expected(warning, product):
                    return warning
    for pattern in (
        _START_PARTIR_RE,
        _START_DESDE_RE,
        _START_INICIA_RE,
        _START_VIGENTE_DEL_RE,
    ):
        for match in pattern.finditer(window):
            if _warning_date_span_overlaps(match.span(), range_spans):
                continue
            parsed = _warning_date_from_parts(
                _parse_warning_parts(match.group("date")), end_of_month=False
            )
            if parsed is None or parsed > reading_date:
                warning = normalize_text(match.group(0))
                if not _warning_is_expected(warning, product):
                    return warning
    for pattern in _WARNING_TERM_RES:
        for match in pattern.finditer(window):
            warning = normalize_text(match.group(0))
            if not _warning_is_expected(warning, product):
                return warning
    for match in _NO_DISPONIBLE_RE.finditer(window):
        sentence = _warning_sentence_around(window, match.start())
        if _WARNING_SUBJECT_RE.search(sentence) is None:
            continue
        warning = normalize_text(match.group(0))
        if not _warning_is_expected(warning, product):
            return warning
    return None


def warning_text_for_page(
    text: str,
    product: SavingsProduct,
    reading_date: date,
    *,
    include_cross_check: bool = False,
) -> str | None:
    patterns: list[str] = []
    if product.pattern is not None:
        patterns.append(product.pattern)
    if product.gat_pattern is not None:
        patterns.append(product.gat_pattern)
    patterns.extend(product.requires)
    if product.valid_until_pattern is not None:
        patterns.append(product.valid_until_pattern)
    if include_cross_check and product.cross_check is not None:
        patterns.append(product.cross_check.pattern)
    spans: list[tuple[int, int]] = []
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            spans.append(match.span(0))
    for start, end in spans:
        window_start = max(0, start - 300)
        window_end = min(len(text), end + 300)
        if product.guard_until is not None:
            boundary = text.find(product.guard_until, end)
            if boundary != -1:
                window_end = min(window_end, boundary)
            if text.startswith(product.guard_until, start):
                before = start
            else:
                before = text.rfind(product.guard_until, 0, start)
            if before != -1:
                window_start = max(window_start, before)
        window = text[window_start:window_end]
        warning = _window_warning(window, reading_date, product)
        if warning is not None:
            return warning
    return None


def resolve_discover_link(
    page: FetchedPage,
    pattern: str,
    official_domains: Iterable[str],
    asset_domains: Iterable[str] = (),
) -> DiscoveredLink:
    compiled = re.compile(pattern)
    domains = tuple(official_domains)
    assets = tuple(asset_domains)
    matches: list[str] = []
    for href in page.links:
        raw = href.strip()
        if not raw or raw.startswith("#"):
            continue
        resolved = urljoin(page.final_url, raw)
        if not is_discovered_document_url(resolved, domains, assets):
            continue
        if compiled.search(resolved) is None:
            continue
        if resolved not in matches:
            matches.append(resolved)
    if not matches:
        return DiscoveredLink("not_found", detail="no official link matched discover_link")
    if len(matches) > 1:
        return DiscoveredLink(
            "ambiguous",
            detail=f"discover_link matched {len(matches)} distinct official links",
        )
    return DiscoveredLink("ok", url=matches[0])


def resolve_script_src(
    page: FetchedPage,
    pattern: str,
    domains: Iterable[str],
) -> str | PageFailure:
    """Return the address of the one script of the page whose whole src matches."""
    compiled = re.compile(pattern)
    matches = [
        resolved
        for resolved in (urljoin(page.final_url, src.strip()) for src in page.scripts)
        if compiled.fullmatch(resolved)
    ]
    if not matches:
        return PageFailure(
            SavingsReasonCode.SCRIPT_DOCUMENT.value, "no script of the page matched"
        )
    if len(matches) > 1:
        return PageFailure(
            SavingsReasonCode.SCRIPT_DOCUMENT.value,
            f"{len(matches)} scripts of the page matched",
        )
    if not is_official_url(matches[0], domains):
        return PageFailure(
            SavingsReasonCode.OFFICIAL_DOMAIN.value,
            "script is not on an official or declared asset domain",
        )
    return matches[0]


def script_names_document(script: str, document_url: str) -> bool:
    """True only when the exact address is a whole quoted string in the script."""
    return any(f"{quote}{document_url}{quote}" in script for quote in ('"', "'", "`"))


def extract_validity(
    text: str, valid_until_pattern: str | None
) -> tuple[bool, date | None, str | None]:
    if valid_until_pattern is None:
        return True, None, None
    compiled = re.compile(valid_until_pattern)
    found: set[date] = set()
    for match in compiled.finditer(text):
        if len(match.group(0)) > MAX_QUOTE_LENGTH:
            return False, None, "validity passage exceeds length limit"
        raw = match.group("valid_until")
        if raw is None:
            return False, None, "validity group is empty"
        try:
            found.add(parse_spanish_date(raw))
        except ValueError as error:
            return False, None, str(error)
    if not found:
        return False, None, "validity date not found"
    if len(found) > 1:
        return False, None, "multiple validity dates found"
    return True, next(iter(found)), None


def compounding_days(compounding: SavingsCompounding, term_days: int | None) -> int:
    if compounding is SavingsCompounding.DAILY:
        return 1
    if compounding is SavingsCompounding.WEEKLY:
        return 7
    if compounding is SavingsCompounding.MONTHLY:
        return 30
    if term_days is None or term_days <= 0:
        raise ValueError("at_term compounding requires a positive term_days")
    return term_days


def implied_gat_nominal(
    rate_percent: Decimal,
    compounding: SavingsCompounding,
    term_days: int | None,
) -> Decimal:
    """GAT = ((1 + rate * d / 360) ** (360 / d) - 1) in exact Decimal."""
    days = Decimal(compounding_days(compounding, term_days))
    rate = rate_percent / Decimal("100")
    with localcontext() as context:
        context.prec = 50
        base = Decimal("1") + rate * days / Decimal("360")
        if base <= 0:
            raise ValueError("non-positive GAT base")
        return (base ** (Decimal("360") / days) - Decimal("1")) * Decimal("100")


def implied_inflation(gat_nominal_percent: Decimal, gat_real_percent: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = 50
        nominal = Decimal("1") + gat_nominal_percent / Decimal("100")
        real = Decimal("1") + gat_real_percent / Decimal("100")
        if real <= 0:
            raise ValueError("non-positive real GAT denominator")
        return nominal / real - Decimal("1")


def check_plausible(rate: Decimal) -> bool:
    return PLAUSIBLE_RATE_MIN_EXCLUSIVE < rate <= PLAUSIBLE_RATE_MAX_INCLUSIVE


def check_gat(
    rate: Decimal,
    gat_nominal: Decimal | None,
    gat_real: Decimal | None,
    compounding: SavingsCompounding,
    term_days: int | None,
) -> tuple[bool, str | None]:
    if gat_nominal is None and gat_real is None:
        return True, None
    if gat_nominal is None or gat_real is None:
        return False, "only one GAT value is published"
    try:
        implied = implied_gat_nominal(rate, compounding, term_days)
        inflation = implied_inflation(gat_nominal, gat_real)
    except (ValueError, InvalidOperation) as error:
        return False, str(error)
    difference = abs(gat_nominal - implied)
    if difference > GAT_TOLERANCE_PERCENTAGE_POINTS:
        return (
            False,
            f"published GAT nominal {gat_nominal} differs from implied {implied:.4f}",
        )
    if not (IMPLIED_INFLATION_MIN <= inflation <= IMPLIED_INFLATION_MAX):
        return False, f"implied inflation {inflation:.4f} is outside 2% to 8%"
    return True, None


def change_is_large(last_rate: Decimal, new_rate: Decimal) -> bool:
    difference = abs(new_rate - last_rate)
    if difference > LARGE_CHANGE_PERCENTAGE_POINTS:
        return True
    if last_rate == 0:
        return new_rate != 0
    return difference / abs(last_rate) > LARGE_CHANGE_RELATIVE


@dataclass(frozen=True)
class FetchedPage:
    requested_url: str
    final_url: str
    text: str
    sha256: str
    links: tuple[str, ...] = ()
    scripts: tuple[str, ...] = ()


@dataclass(frozen=True)
class PageFailure:
    code: str
    detail: str = ""


PageResult = FetchedPage | PageFailure


@dataclass(frozen=True)
class PublishedValue:
    rate: Decimal
    gat_nominal: Decimal | None
    gat_real: Decimal | None
    quote: str
    reading_date: date
    sha256: str
    expiry: date
    valid_until: date | None
    quotes: tuple[str, ...] = ()


@dataclass(frozen=True)
class PendingChange:
    rate: Decimal
    gat_nominal: Decimal | None
    gat_real: Decimal | None
    reading_date: date
    quotes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProductHistory:
    last_published: PublishedValue | None = None
    pending_change: PendingChange | None = None
    withdrawn: bool = False
    needs_confirmation: bool = False


@dataclass(frozen=True)
class SavingsState:
    products: Mapping[str, ProductHistory] = field(default_factory=dict)


@dataclass(frozen=True)
class LargeChangeDecision:
    passed: bool
    pending_change: PendingChange | None


def decide_large_change(
    *,
    rate: Decimal,
    gat_nominal: Decimal | None,
    gat_real: Decimal | None,
    reading_date: date,
    history: ProductHistory | None,
    quotes: tuple[str, ...] = (),
) -> LargeChangeDecision:
    last = history.last_published if history is not None else None
    current = (rate, gat_nominal, gat_real)
    pending = history.pending_change if history is not None else None
    if last is None:
        if pending is None:
            return LargeChangeDecision(passed=True, pending_change=None)
        pending_values = (pending.rate, pending.gat_nominal, pending.gat_real)
        if pending_values == current and pending.reading_date < reading_date:
            return LargeChangeDecision(passed=True, pending_change=None)
        if pending_values == current:
            return LargeChangeDecision(passed=False, pending_change=pending)
        return LargeChangeDecision(
            passed=False,
            pending_change=PendingChange(
                rate=rate,
                gat_nominal=gat_nominal,
                gat_real=gat_real,
                reading_date=reading_date,
                quotes=quotes,
            ),
        )
    if not change_is_large(last.rate, rate):
        return LargeChangeDecision(passed=True, pending_change=None)
    if pending is not None:
        pending_values = (pending.rate, pending.gat_nominal, pending.gat_real)
        if pending_values == current and pending.reading_date < reading_date:
            return LargeChangeDecision(passed=True, pending_change=None)
        if pending_values == current:
            return LargeChangeDecision(passed=False, pending_change=pending)
    return LargeChangeDecision(
        passed=False,
        pending_change=PendingChange(
            rate=rate,
            gat_nominal=gat_nominal,
            gat_real=gat_real,
            reading_date=reading_date,
            quotes=quotes,
        ),
    )


@dataclass(frozen=True)
class ProductEvaluation:
    product_id: str
    institution_id: str
    status: SavingsRateStatus
    reason_codes: tuple[str, ...]
    reading_date: date | None
    quote: str | None
    sha256: str | None
    expiry: date | None
    rate: Decimal | None = None
    gat_nominal: Decimal | None = None
    gat_real: Decimal | None = None
    valid_until: date | None = None
    detail: str | None = None
    notes: tuple[str, ...] = ()
    quotes: tuple[str, ...] = ()
    next_history: ProductHistory = field(default_factory=ProductHistory)


def _unique_codes(codes: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(codes))


def _expiry_date(valid_until: date | None, reading_date: date) -> date:
    freshness_limit = reading_date + timedelta(days=FRESHNESS_DAYS)
    if valid_until is None:
        return freshness_limit
    return min(valid_until, freshness_limit)


def _evaluate_page_failures(
    product: SavingsProduct,
    institution: SavingsInstitution,
    failure_pages: tuple[PageResult, ...],
    current_history: ProductHistory,
    reading_date: date,
    *,
    needs_confirmation: bool = False,
) -> ProductEvaluation | None:
    failures = [page for page in failure_pages if isinstance(page, PageFailure)]
    if not failures:
        return None
    failure_codes = _unique_codes(page.code for page in failures)
    if len(failures) == 2 and all(code in UNREACHABLE_CODES for code in failure_codes):
        previous = current_history.last_published
        detail = "; ".join(page.detail for page in failures if page.detail) or None
        if previous is not None and not current_history.withdrawn and not needs_confirmation:
            if previous.expiry >= reading_date:
                return ProductEvaluation(
                    product_id=product.id,
                    institution_id=institution.id,
                    status=SavingsRateStatus.PUBLISHED,
                    reason_codes=(),
                    reading_date=previous.reading_date,
                    quote=previous.quote,
                    sha256=previous.sha256,
                    expiry=previous.expiry,
                    rate=previous.rate,
                    gat_nominal=previous.gat_nominal,
                    gat_real=previous.gat_real,
                    valid_until=previous.valid_until,
                    notes=failure_codes,
                    quotes=previous.quotes,
                    next_history=ProductHistory(
                        last_published=previous,
                        pending_change=current_history.pending_change,
                        withdrawn=False,
                        needs_confirmation=needs_confirmation,
                    ),
                )
            reasons = list(failure_codes)
            reasons.append(SavingsReasonCode.FRESHNESS.value)
            return ProductEvaluation(
                product_id=product.id,
                institution_id=institution.id,
                status=SavingsRateStatus.HIDDEN,
                reason_codes=_unique_codes(reasons),
                reading_date=previous.reading_date,
                quote=previous.quote,
                sha256=previous.sha256,
                expiry=previous.expiry,
                rate=previous.rate,
                gat_nominal=previous.gat_nominal,
                gat_real=previous.gat_real,
                valid_until=previous.valid_until,
                detail="previous rate expired after it could not be read again",
                quotes=previous.quotes,
                next_history=ProductHistory(
                    last_published=previous,
                    pending_change=None,
                    withdrawn=True,
                    needs_confirmation=needs_confirmation,
                ),
            )
        if previous is not None:
            reasons = list(failure_codes)
            expired = previous.expiry < reading_date
            if expired:
                reasons.append(SavingsReasonCode.FRESHNESS.value)
            return ProductEvaluation(
                product_id=product.id,
                institution_id=institution.id,
                status=SavingsRateStatus.HIDDEN,
                reason_codes=_unique_codes(reasons),
                reading_date=previous.reading_date,
                quote=previous.quote,
                sha256=previous.sha256,
                expiry=previous.expiry,
                rate=previous.rate,
                gat_nominal=previous.gat_nominal,
                gat_real=previous.gat_real,
                valid_until=previous.valid_until,
                detail="previous published value was withdrawn by an earlier result"
                + (f"; {detail}" if detail else ""),
                quotes=previous.quotes,
                next_history=ProductHistory(
                    last_published=previous,
                    pending_change=None,
                    withdrawn=True,
                    needs_confirmation=needs_confirmation,
                ),
            )
        return ProductEvaluation(
            product_id=product.id,
            institution_id=institution.id,
            status=SavingsRateStatus.HIDDEN,
            reason_codes=failure_codes,
            reading_date=None,
            quote=None,
            sha256=None,
            expiry=None,
            detail=detail,
            next_history=ProductHistory(
                last_published=current_history.last_published,
                pending_change=current_history.pending_change,
                withdrawn=True,
                needs_confirmation=needs_confirmation,
            ),
        )

    failure_reasons = list(failure_codes)
    if len(failures) == 1:
        failure_reasons.append(SavingsReasonCode.TWO_READINGS.value)
    previous = current_history.last_published
    detail = "; ".join(page.detail for page in failures if page.detail) or None
    return ProductEvaluation(
        product_id=product.id,
        institution_id=institution.id,
        status=SavingsRateStatus.HIDDEN,
        reason_codes=_unique_codes(failure_reasons),
        reading_date=previous.reading_date if previous is not None else reading_date,
        quote=previous.quote if previous is not None else None,
        sha256=previous.sha256 if previous is not None else None,
        expiry=previous.expiry if previous is not None else None,
        rate=previous.rate if previous is not None else None,
        gat_nominal=previous.gat_nominal if previous is not None else None,
        gat_real=previous.gat_real if previous is not None else None,
        valid_until=previous.valid_until if previous is not None else None,
        detail=detail,
        quotes=previous.quotes if previous is not None else (),
        next_history=ProductHistory(
            last_published=current_history.last_published,
            pending_change=None,
            withdrawn=True,
            needs_confirmation=needs_confirmation,
        ),
    )


def _evaluate_script_chain(
    product: SavingsProduct,
    institution: SavingsInstitution,
    source_pages: tuple[PageResult, ...],
    script_checks: tuple[PageFailure | None, ...],
    document_pages: tuple[PageResult, ...],
    history: ProductHistory,
    reading_date: date,
    *,
    needs_confirmation: bool,
) -> ProductEvaluation | None:
    """Hide on any failure between the public page and its script-named document.

    Unlike an outage of an ordinary page, no earlier value is reused.  The detail
    never carries the script's or the document's address.
    """
    codes: list[str] = []
    details: list[str] = []
    failed_readings = 0
    for source, script_failure, document in zip(
        source_pages, script_checks, document_pages, strict=True
    ):
        if isinstance(source, PageFailure):
            step, failure = "source page", source
        elif script_failure is not None:
            step, failure = "script", script_failure
        elif isinstance(document, PageFailure):
            step, failure = "rate document", document
        else:
            continue
        failed_readings += 1
        codes.append(failure.code)
        safe = re.sub(r"https?://\S+", "[address]", failure.detail)
        details.append(f"{step}: {safe}")
    if not failed_readings:
        return None
    codes.append(SavingsReasonCode.SCRIPT_DOCUMENT.value)
    if failed_readings == 1:
        codes.append(SavingsReasonCode.TWO_READINGS.value)
    return ProductEvaluation(
        product_id=product.id,
        institution_id=institution.id,
        status=SavingsRateStatus.HIDDEN,
        reason_codes=_unique_codes(codes),
        reading_date=reading_date,
        quote=None,
        sha256=None,
        expiry=None,
        detail="; ".join(dict.fromkeys(details)),
        next_history=ProductHistory(
            last_published=history.last_published,
            pending_change=None,
            withdrawn=True,
            needs_confirmation=needs_confirmation,
        ),
    )


def evaluate_product(
    institution: SavingsInstitution,
    product: SavingsProduct,
    pages: tuple[PageResult, ...],
    cross_pages: tuple[PageResult, ...] | None,
    history: ProductHistory | None,
    reading_date: date,
    *,
    previous_state_unreadable: bool = False,
    discovery_pages: tuple[PageResult, ...] | None = None,
    script_checks: tuple[PageFailure | None, ...] | None = None,
) -> ProductEvaluation:
    """Evaluate every rule for one product and return its decision and next state."""
    current_history = history or ProductHistory()
    needs_confirmation = previous_state_unreadable or current_history.needs_confirmation
    if institution.link_only or product.link_only:
        detail = product.link_only_reason or institution.link_only_reason
        return ProductEvaluation(
            product_id=product.id,
            institution_id=institution.id,
            status=SavingsRateStatus.HIDDEN,
            reason_codes=(SavingsReasonCode.LINK_ONLY.value,),
            reading_date=None,
            quote=None,
            sha256=None,
            expiry=None,
            detail=detail,
            next_history=ProductHistory(
                last_published=current_history.last_published,
                pending_change=None,
                withdrawn=True,
                needs_confirmation=needs_confirmation,
            ),
        )

    if len(pages) != 2:
        raise ValueError("two readings are required")

    discovered_url: str | None = None
    landing_pages: tuple[PageResult, ...] | None = None
    if product.discover_link is not None:
        if discovery_pages is None or len(discovery_pages) != 2:
            raise ValueError("discovery pages are required for discover_link")
        landing_pages = discovery_pages
        discovery_failure = _evaluate_page_failures(
            product,
            institution,
            landing_pages,
            current_history,
            reading_date,
            needs_confirmation=needs_confirmation,
        )
        if discovery_failure is not None:
            return discovery_failure
        landing1 = landing_pages[0]
        landing2 = landing_pages[1]
        if not isinstance(landing1, FetchedPage) or not isinstance(landing2, FetchedPage):
            raise AssertionError("landing fetch failures should have returned earlier")
        link1 = resolve_discover_link(
            landing1,
            product.discover_link.pattern,
            institution.official_domains,
            institution.official_asset_domains,
        )
        link2 = resolve_discover_link(
            landing2,
            product.discover_link.pattern,
            institution.official_domains,
            institution.official_asset_domains,
        )
        if link1.status != "ok" or link2.status != "ok":
            detail = link1.detail or link2.detail or "discover_link failed"
            return ProductEvaluation(
                product_id=product.id,
                institution_id=institution.id,
                status=SavingsRateStatus.HIDDEN,
                reason_codes=(SavingsReasonCode.QUOTE_FOUND.value,),
                reading_date=reading_date,
                quote=None,
                sha256=landing1.sha256,
                expiry=None,
                detail=detail,
                next_history=ProductHistory(
                    last_published=current_history.last_published,
                    pending_change=None,
                    withdrawn=True,
                    needs_confirmation=needs_confirmation,
                ),
            )
        if link1.url != link2.url:
            return ProductEvaluation(
                product_id=product.id,
                institution_id=institution.id,
                status=SavingsRateStatus.HIDDEN,
                reason_codes=(SavingsReasonCode.TWO_READINGS.value,),
                reading_date=reading_date,
                quote=None,
                sha256=landing1.sha256,
                expiry=None,
                detail="discover_link changed between the two readings",
                next_history=ProductHistory(
                    last_published=current_history.last_published,
                    pending_change=None,
                    withdrawn=True,
                    needs_confirmation=needs_confirmation,
                ),
            )
        discovered_url = link1.url

    if product.script_document is not None:
        if discovery_pages is None or script_checks is None:
            raise ValueError("source pages and script checks are required for script_document")
        landing_pages = discovery_pages
        chain_failure = _evaluate_script_chain(
            product,
            institution,
            discovery_pages,
            script_checks,
            pages,
            current_history,
            reading_date,
            needs_confirmation=needs_confirmation,
        )
        if chain_failure is not None:
            return chain_failure
        discovered_url = product.script_document.url

    failure = _evaluate_page_failures(
        product,
        institution,
        pages,
        current_history,
        reading_date,
        needs_confirmation=needs_confirmation,
    )
    if failure is not None:
        return failure

    first_page = pages[0]
    second_page = pages[1]
    if not isinstance(first_page, FetchedPage) or not isinstance(second_page, FetchedPage):
        raise AssertionError("fetch failures should have returned earlier")
    if landing_pages is not None and not all(
        isinstance(page, FetchedPage) for page in landing_pages
    ):
        raise AssertionError("landing fetch failures should have returned earlier")
    reasons: list[str] = []
    notes: list[str] = []

    # official_domain
    landing_ok = True
    if landing_pages is not None:
        landing_ok = all(
            isinstance(page, FetchedPage)
            and is_official_url(page.final_url, institution.official_domains)
            for page in landing_pages
        )
    document_ok = True
    for page in (first_page, second_page):
        if product.discover_link is not None:
            if not is_discovered_document_url(
                page.final_url,
                institution.official_domains,
                institution.official_asset_domains,
            ) or not is_discovered_document_url(
                page.requested_url,
                institution.official_domains,
                institution.official_asset_domains,
            ):
                document_ok = False
        elif product.script_document is not None:
            if not is_official_url(page.final_url, institution.official_asset_domains):
                document_ok = False
        elif not is_official_url(page.final_url, institution.official_domains):
            document_ok = False
    if not landing_ok or not document_ok:
        reasons.append(SavingsReasonCode.OFFICIAL_DOMAIN.value)

    # context_changed (structural guard around every evidence passage)
    context_problem = _context_changed_detail(product, first_page, second_page, cross_pages)
    if context_problem is not None:
        reasons.append(SavingsReasonCode.CONTEXT_CHANGED.value)
        notes.append(f"context changed: {context_problem}")

    # quote_found
    extraction1 = extract_evidence(first_page.text, product)
    extraction2 = extract_evidence(second_page.text, product)
    values1 = extraction1.values
    values2 = extraction2.values
    if values1 is None or values2 is None:
        reasons.append(SavingsReasonCode.QUOTE_FOUND.value)
        detail = (
            extraction1.detail or extraction2.detail or f"{extraction1.status}/{extraction2.status}"
        )
        return _hidden_after_extraction_failure(
            institution,
            product,
            current_history,
            reading_date,
            reasons,
            values1,
            first_page,
            detail,
            needs_confirmation=needs_confirmation,
        )

    # warning_text (global guard around every matched passage)
    same_page_cross = (
        product.cross_check is not None
        and product.cross_check.url == product.source_url
    )
    warning1 = warning_text_for_page(
        first_page.text,
        product,
        reading_date,
        include_cross_check=same_page_cross,
    )
    warning2 = warning_text_for_page(
        second_page.text,
        product,
        reading_date,
        include_cross_check=same_page_cross,
    )
    warning = warning1 or warning2
    if warning is None and product.cross_check is not None and cross_pages is not None:
        for cross_page in cross_pages:
            if isinstance(cross_page, FetchedPage):
                warning = warning_text_for_page(
                    cross_page.text,
                    product,
                    reading_date,
                    include_cross_check=True,
                )
                if warning is not None:
                    break
    if warning is not None:
        reasons.append(SavingsReasonCode.WARNING_TEXT.value)
        notes.append(f"warning text: {warning}")

    # two_readings
    if _signature(values1) != _signature(values2) or (
        discovered_url is not None
        and any(
            not isinstance(page, FetchedPage) or page.requested_url != discovered_url
            for page in (first_page, second_page)
        )
    ):
        reasons.append(SavingsReasonCode.TWO_READINGS.value)

    # in_force
    valid_ok1, valid_until, valid_detail = extract_validity(
        first_page.text, product.valid_until_pattern
    )
    valid_ok2, valid_until2, _ = extract_validity(second_page.text, product.valid_until_pattern)
    if not valid_ok1:
        reasons.append(SavingsReasonCode.IN_FORCE.value)
        if valid_detail:
            notes.append(valid_detail)
        valid_until = None
    elif not valid_ok2 or valid_until2 != valid_until:
        reasons.append(SavingsReasonCode.TWO_READINGS.value)
    if valid_until is not None and valid_until < reading_date:
        reasons.append(SavingsReasonCode.IN_FORCE.value)
        notes.append(f"valid until {valid_until.isoformat()} is in the past")

    rate = values1.rate
    gat_nominal = values1.gat_nominal
    gat_real = values1.gat_real

    # plausible
    if not check_plausible(rate):
        reasons.append(SavingsReasonCode.PLAUSIBLE.value)

    # gat_matches
    gat_ok, gat_detail = check_gat(
        rate,
        gat_nominal,
        gat_real,
        product.compounding,
        product.term_days,
    )
    if not gat_ok:
        reasons.append(SavingsReasonCode.GAT_MATCHES.value)
        if gat_detail:
            notes.append(gat_detail)

    # confirmed_by_second_method. A configured cross_check must agree even when a GAT is read,
    # otherwise a page that changed its rate would not stop an older document from publishing.
    if gat_nominal is None or product.cross_check is not None:
        confirmed, confirm_detail = _confirm_cross_check(
            institution,
            product,
            values1,
            first_page,
            cross_pages,
        )
        if not confirmed:
            reasons.append(SavingsReasonCode.CONFIRMED_BY_SECOND_METHOD.value)
            if confirm_detail:
                notes.append(confirm_detail)

    expiry = _expiry_date(valid_until, reading_date)

    # freshness
    if expiry < reading_date:
        reasons.append(SavingsReasonCode.FRESHNESS.value)

    # large_change
    large = decide_large_change(
        rate=rate,
        gat_nominal=gat_nominal,
        gat_real=gat_real,
        reading_date=reading_date,
        history=current_history,
        quotes=values1.quotes,
    )
    if not large.passed:
        reasons.append(SavingsReasonCode.LARGE_CHANGE.value)

    other_failures = [
        code
        for code in reasons
        if code
        not in {
            SavingsReasonCode.LARGE_CHANGE.value,
        }
    ]
    if other_failures:
        return ProductEvaluation(
            product_id=product.id,
            institution_id=institution.id,
            status=SavingsRateStatus.HIDDEN,
            reason_codes=_unique_codes(reasons),
            reading_date=reading_date,
            quote=values1.quote,
            sha256=first_page.sha256,
            expiry=expiry,
            rate=rate,
            gat_nominal=gat_nominal,
            gat_real=gat_real,
            valid_until=valid_until,
            detail="; ".join(notes) or None,
            quotes=values1.quotes,
            next_history=ProductHistory(
                last_published=current_history.last_published,
                pending_change=None,
                withdrawn=True,
                needs_confirmation=needs_confirmation,
            ),
        )

    if needs_confirmation:
        pending = PendingChange(
            rate=rate,
            gat_nominal=gat_nominal,
            gat_real=gat_real,
            reading_date=reading_date,
            quotes=values1.quotes,
        )
        return ProductEvaluation(
            product_id=product.id,
            institution_id=institution.id,
            status=SavingsRateStatus.HELD,
            reason_codes=(SavingsReasonCode.PREVIOUS_STATE_UNREADABLE.value,),
            reading_date=reading_date,
            quote=values1.quote,
            sha256=first_page.sha256,
            expiry=expiry,
            rate=rate,
            gat_nominal=gat_nominal,
            gat_real=gat_real,
            valid_until=valid_until,
            detail=(
                "previous state is unreadable; value is held pending until a later day confirms it"
            ),
            quotes=values1.quotes,
            next_history=ProductHistory(
                last_published=None,
                pending_change=pending,
                withdrawn=True,
                needs_confirmation=False,
            ),
        )

    if not large.passed:
        return ProductEvaluation(
            product_id=product.id,
            institution_id=institution.id,
            status=SavingsRateStatus.HELD,
            reason_codes=_unique_codes(reasons),
            reading_date=reading_date,
            quote=values1.quote,
            sha256=first_page.sha256,
            expiry=expiry,
            rate=rate,
            gat_nominal=gat_nominal,
            gat_real=gat_real,
            valid_until=valid_until,
            detail="change is held until a later day reads the same value",
            quotes=values1.quotes,
            next_history=ProductHistory(
                last_published=current_history.last_published,
                pending_change=large.pending_change,
                withdrawn=True,
                needs_confirmation=False,
            ),
        )

    published_record = PublishedValue(
        rate=rate,
        gat_nominal=gat_nominal,
        gat_real=gat_real,
        quote=values1.quote,
        reading_date=reading_date,
        sha256=first_page.sha256,
        expiry=expiry,
        valid_until=valid_until,
        quotes=values1.quotes,
    )
    return ProductEvaluation(
        product_id=product.id,
        institution_id=institution.id,
        status=SavingsRateStatus.PUBLISHED,
        reason_codes=(),
        reading_date=reading_date,
        quote=values1.quote,
        sha256=first_page.sha256,
        expiry=expiry,
        rate=rate,
        gat_nominal=gat_nominal,
        gat_real=gat_real,
        valid_until=valid_until,
        detail="; ".join(notes) or None,
        quotes=values1.quotes,
        next_history=ProductHistory(
            last_published=published_record,
            pending_change=None,
            withdrawn=False,
            needs_confirmation=False,
        ),
    )


def _hidden_after_extraction_failure(
    institution: SavingsInstitution,
    product: SavingsProduct,
    history: ProductHistory,
    reading_date: date,
    reasons: list[str],
    values: ExtractedValues | None,
    first_page: FetchedPage,
    detail: str | None,
    *,
    needs_confirmation: bool = False,
) -> ProductEvaluation:
    valid_ok, valid_until, _ = extract_validity(first_page.text, product.valid_until_pattern)
    expiry = (
        _expiry_date(valid_until, reading_date) if valid_ok or valid_until is not None else None
    )
    previous = history.last_published
    return ProductEvaluation(
        product_id=product.id,
        institution_id=institution.id,
        status=SavingsRateStatus.HIDDEN,
        reason_codes=_unique_codes(reasons),
        reading_date=reading_date,
        quote=values.quote if values is not None else None,
        sha256=first_page.sha256,
        expiry=expiry,
        rate=values.rate if values is not None else None,
        gat_nominal=values.gat_nominal if values is not None else None,
        gat_real=values.gat_real if values is not None else None,
        valid_until=valid_until,
        detail=detail,
        quotes=values.quotes if values is not None else (),
        next_history=ProductHistory(
            last_published=previous,
            pending_change=None,
            withdrawn=True,
            needs_confirmation=needs_confirmation,
        ),
    )


def _confirm_cross_check(
    institution: SavingsInstitution,
    product: SavingsProduct,
    primary: ExtractedValues,
    primary_page: FetchedPage,
    cross_pages: tuple[PageResult, ...] | None,
) -> tuple[bool, str | None]:
    cross = product.cross_check
    if cross is None:
        return False, "page publishes no GAT and has no cross_check"
    if cross_pages is None or len(cross_pages) != 2:
        return False, "cross_check page was not read twice"
    if any(isinstance(page, PageFailure) for page in cross_pages):
        return False, "cross_check page could not be read"
    fetched = tuple(page for page in cross_pages if isinstance(page, FetchedPage))
    if len(fetched) != 2:
        return False, "cross_check page could not be read"
    if not all(is_official_url(page.final_url, institution.official_domains) for page in fetched):
        return False, "cross_check final URL is outside official domains"
    # With a linked or script-named document the primary passage is not in source_url.
    same_url = (
        cross.url == product.source_url
        and product.discover_link is None
        and product.script_document is None
    )
    for page in fetched:
        extraction = extract_pattern(page.text, cross.pattern)
        if extraction.values is None:
            return False, f"cross_check did not match: {extraction.status}"
        if extraction.values.rate != primary.rate:
            return False, (f"cross_check rate {extraction.values.rate} differs from {primary.rate}")
        if same_url:
            start, end = extraction.values.span
            p_start, p_end = primary.span
            if not (end <= p_start or p_end <= start):
                return False, "cross_check matched the same passage"
    return True, None


def _reading_at(
    readings: Mapping[str, tuple[PageResult, PageResult]],
    url: str | None,
    index: int,
) -> PageResult | None:
    if url is None:
        return None
    pair = readings.get(url)
    if pair is None:
        return None
    return pair[index]


def evaluate_document(
    document: SavingsRatesDocument,
    readings: Mapping[str, tuple[PageResult, PageResult]],
    cross_readings: Mapping[str, tuple[PageResult, PageResult]],
    previous_state: SavingsState,
    reading_date: date,
    *,
    previous_state_unreadable: bool = False,
    script_checks: tuple[Mapping[str, PageFailure | None], ...] = ({}, {}),
) -> tuple[dict[str, ProductEvaluation], SavingsState]:
    """Evaluate all configured products and produce the next state."""
    evaluations: dict[str, ProductEvaluation] = {}
    next_products = dict(previous_state.products)
    for product in document.products:
        institution = document.institution_by_id(product.institution_id)
        history = previous_state.products.get(product.id)
        primary_pages = readings.get(product.source_url)
        if primary_pages is None:
            primary_pages = (
                PageFailure(SavingsReasonCode.UNREACHABLE.value, "page was not requested"),
                PageFailure(SavingsReasonCode.UNREACHABLE.value, "page was not requested"),
            )
        cross_pages: tuple[PageResult, PageResult] | None = None
        if product.cross_check is not None:
            cross_pages = cross_readings.get(product.cross_check.url)
        discovery_pages: tuple[PageResult, PageResult] | None = None
        document_pages = primary_pages
        if product.discover_link is not None and not product.link_only:
            discovery_pages = primary_pages
            discovered_urls: list[str | None] = []
            for primary_page in primary_pages:
                if isinstance(primary_page, FetchedPage):
                    found = resolve_discover_link(
                        primary_page,
                        product.discover_link.pattern,
                        institution.official_domains,
                        institution.official_asset_domains,
                    )
                    discovered_urls.append(found.url if found.status == "ok" else None)
                else:
                    discovered_urls.append(None)
            doc_pages: list[PageResult] = []
            for index, url in enumerate(discovered_urls):
                document_page = _reading_at(readings, url, index)
                if document_page is None:
                    document_page = PageFailure(
                        SavingsReasonCode.QUOTE_FOUND.value,
                        "discovered document was not read",
                    )
                doc_pages.append(document_page)
            document_pages = (doc_pages[0], doc_pages[1])
        product_checks: tuple[PageFailure | None, ...] | None = None
        if product.script_document is not None and not product.link_only:
            discovery_pages = primary_pages
            unchecked = PageFailure(
                SavingsReasonCode.SCRIPT_DOCUMENT.value, "script was not checked"
            )
            product_checks = tuple(
                checks.get(product.id, unchecked) for checks in script_checks
            )
            unread = PageFailure(
                SavingsReasonCode.UNREACHABLE.value, "document was not requested"
            )
            document_pages = readings.get(product.script_document.url, (unread, unread))
        evaluation = evaluate_product(
            institution,
            product,
            document_pages,
            cross_pages,
            history,
            reading_date,
            previous_state_unreadable=previous_state_unreadable,
            discovery_pages=discovery_pages,
            script_checks=product_checks,
        )
        evaluations[product.id] = evaluation
        next_products[product.id] = evaluation.next_history
    return evaluations, SavingsState(products=next_products)


# ---------------------------------------------------------------------------
# State serialization


def _decimal_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")


def _parse_state_decimal(value: object, field_name: str) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"state {field_name} must be a decimal string or null")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"state {field_name} is not a decimal string") from None
    if not amount.is_finite():
        raise ValueError(f"state {field_name} must be finite")
    return amount


def _parse_state_date(value: object, field_name: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"state {field_name} must be an ISO date string")
    return date.fromisoformat(value)


def _require_mapping_keys(payload: object, expected: set[str], label: str) -> Mapping[str, object]:
    if not isinstance(payload, dict):
        raise ValueError(f"state {label} must be an object")
    if set(payload) != expected:
        raise ValueError(f"state {label} has unexpected or missing keys")
    return payload


def _parse_state_quotes(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"state {label} must be a list of quote strings")
    return tuple(value)


def _check_state_rate(rate: Decimal, label: str) -> None:
    if not (PLAUSIBLE_RATE_MIN_EXCLUSIVE < rate <= PLAUSIBLE_RATE_MAX_INCLUSIVE):
        raise ValueError(f"state {label} rate is outside 0 < rate <= 20")


def _check_state_reading_date(reading_date: date, today: date, label: str) -> None:
    if reading_date > today:
        raise ValueError(f"state {label} reading_date is in the future")


def parse_previous_state(payload: object, today: date | None = None) -> SavingsState:
    today = today or date.today()
    root = _require_mapping_keys(payload, {"schema_version", "products"}, "root")
    version = root["schema_version"]
    if version not in (1, 2, 3):
        raise ValueError("unsupported state schema_version")
    raw_products = root["products"]
    if not isinstance(raw_products, dict):
        raise ValueError("state products must be an object")
    products: dict[str, ProductHistory] = {}
    for product_id, raw_history in raw_products.items():
        if not isinstance(product_id, str) or not product_id:
            raise ValueError("state product id must be a non-empty string")
        history_keys = {"last_published", "pending_change"}
        if version == 3:
            history_keys.add("withdrawn")
            if isinstance(raw_history, dict) and "needs_confirmation" in raw_history:
                history_keys.add("needs_confirmation")
        history_raw = _require_mapping_keys(raw_history, history_keys, f"product {product_id}")
        if version == 3:
            withdrawn = history_raw["withdrawn"]
            if not isinstance(withdrawn, bool):
                raise ValueError("state withdrawn must be a boolean")
            needs_confirmation = history_raw.get("needs_confirmation", False)
            if not isinstance(needs_confirmation, bool):
                raise ValueError("state needs_confirmation must be a boolean")
        else:
            # Older state versions cannot prove the previous result was published.
            withdrawn = True
            needs_confirmation = False
        last_raw = history_raw["last_published"]
        last: PublishedValue | None = None
        if last_raw is not None:
            last_keys = {
                "rate",
                "gat_nominal",
                "gat_real",
                "quote",
                "reading_date",
                "sha256",
                "expiry",
                "valid_until",
            }
            if version in (2, 3):
                last_keys.add("quotes")
            item = _require_mapping_keys(
                last_raw,
                last_keys,
                f"last_published of {product_id}",
            )
            rate = _parse_state_decimal(item["rate"], "rate")
            if rate is None:
                raise ValueError("state rate must not be null")
            _check_state_rate(rate, "last_published")
            quote = item["quote"]
            sha256 = item["sha256"]
            if not isinstance(quote, str) or not isinstance(sha256, str):
                raise ValueError("state quote and sha256 must be strings")
            valid_until_raw = item["valid_until"]
            valid_until = (
                None
                if valid_until_raw is None
                else _parse_state_date(valid_until_raw, "valid_until")
            )
            quotes = (
                _parse_state_quotes(item["quotes"], f"quotes of {product_id}")
                if version in (2, 3)
                else (quote,)
            )
            reading_date = _parse_state_date(item["reading_date"], "reading_date")
            _check_state_reading_date(reading_date, today, f"last_published of {product_id}")
            expiry = _parse_state_date(item["expiry"], "expiry")
            if expiry > reading_date + timedelta(days=FRESHNESS_DAYS):
                raise ValueError(
                    f"state expiry of {product_id} exceeds reading date + {FRESHNESS_DAYS} days"
                )
            last = PublishedValue(
                rate=rate,
                gat_nominal=_parse_state_decimal(item["gat_nominal"], "gat_nominal"),
                gat_real=_parse_state_decimal(item["gat_real"], "gat_real"),
                quote=quote,
                reading_date=reading_date,
                sha256=sha256,
                expiry=expiry,
                valid_until=valid_until,
                quotes=quotes,
            )
        pending_raw = history_raw["pending_change"]
        pending: PendingChange | None = None
        if pending_raw is not None:
            pending_keys = {"rate", "gat_nominal", "gat_real", "reading_date"}
            if version in (2, 3):
                pending_keys.add("quotes")
            item = _require_mapping_keys(
                pending_raw,
                pending_keys,
                f"pending_change of {product_id}",
            )
            rate = _parse_state_decimal(item["rate"], "rate")
            if rate is None:
                raise ValueError("pending state rate must not be null")
            _check_state_rate(rate, "pending_change")
            pending_quotes = (
                _parse_state_quotes(item["quotes"], f"pending quotes of {product_id}")
                if version in (2, 3)
                else ()
            )
            pending_reading_date = _parse_state_date(item["reading_date"], "pending reading_date")
            _check_state_reading_date(
                pending_reading_date, today, f"pending_change of {product_id}"
            )
            pending = PendingChange(
                rate=rate,
                gat_nominal=_parse_state_decimal(item["gat_nominal"], "gat_nominal"),
                gat_real=_parse_state_decimal(item["gat_real"], "gat_real"),
                reading_date=pending_reading_date,
                quotes=pending_quotes,
            )
        products[product_id] = ProductHistory(
            last_published=last,
            pending_change=pending,
            withdrawn=withdrawn,
            needs_confirmation=needs_confirmation,
        )
    return SavingsState(products=products)


def state_to_dict(state: SavingsState) -> dict[str, object]:
    products: dict[str, object] = {}
    for product_id in sorted(state.products):
        history = state.products[product_id]
        last = history.last_published
        last_payload: dict[str, object] | None = None
        if last is not None:
            last_payload = {
                "rate": _decimal_text(last.rate),
                "gat_nominal": _decimal_text(last.gat_nominal),
                "gat_real": _decimal_text(last.gat_real),
                "quote": last.quote,
                "quotes": list(last.quotes),
                "reading_date": last.reading_date.isoformat(),
                "sha256": last.sha256,
                "expiry": last.expiry.isoformat(),
                "valid_until": None if last.valid_until is None else last.valid_until.isoformat(),
            }
        pending = history.pending_change
        pending_payload: dict[str, object] | None = None
        if pending is not None:
            pending_payload = {
                "rate": _decimal_text(pending.rate),
                "gat_nominal": _decimal_text(pending.gat_nominal),
                "gat_real": _decimal_text(pending.gat_real),
                "quotes": list(pending.quotes),
                "reading_date": pending.reading_date.isoformat(),
            }
        products[product_id] = {
            "last_published": last_payload,
            "pending_change": pending_payload,
            "withdrawn": history.withdrawn,
            "needs_confirmation": history.needs_confirmation,
        }
    return {"schema_version": 3, "products": products}
