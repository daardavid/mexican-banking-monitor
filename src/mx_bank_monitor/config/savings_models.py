from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Annotated, Self
from urllib.parse import urlsplit

from pydantic import (
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    model_validator,
)

from mx_bank_monitor.config.models import (
    ContractModel,
    Identifier,
    NonEmptyText,
    PositiveVersion,
)

SAVINGS_RATES_SCHEMA_VERSION = 2

_UNBOUNDED_QUANTIFIER = re.compile(r"(?<!\\)(?:\*|\+|\{[0-9]+,\}|\{[0-9]+,\s*\})")


def _parse_exact_nonnegative_decimal(value: object) -> Decimal:
    if isinstance(value, Decimal):
        amount = value
    else:
        if not isinstance(value, str) or not value or value.strip() != value:
            raise ValueError("amount must be an exact decimal text")
        try:
            amount = Decimal(value)
        except InvalidOperation:
            raise ValueError("amount must be an exact decimal text") from None
    if not amount.is_finite():
        raise ValueError("amount must be finite")
    if amount < 0:
        raise ValueError("amount must not be negative")
    return amount


NonNegativeExactDecimal = Annotated[Decimal, BeforeValidator(_parse_exact_nonnegative_decimal)]


def _validate_https_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("must be an absolute https URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("must not contain credentials")
    if any(character.isspace() for character in value):
        raise ValueError("must not contain whitespace")
    return value


HttpsUrl = Annotated[
    str,
    StringConstraints(strict=True, min_length=1),
    BeforeValidator(_validate_https_url),
]


def _compile_checked_pattern(value: str) -> re.Pattern[str]:
    if _UNBOUNDED_QUANTIFIER.search(value):
        raise ValueError("pattern must not contain unbounded quantifiers")
    try:
        compiled = re.compile(value)
    except re.error as error:
        raise ValueError(f"invalid regular expression: {error}") from None
    if "rate" not in compiled.groupindex:
        raise ValueError("pattern must declare a named group 'rate'")
    has_nominal = "gat_nominal" in compiled.groupindex
    has_real = "gat_real" in compiled.groupindex
    if has_nominal != has_real:
        raise ValueError("pattern must declare both gat_nominal and gat_real or neither")
    return compiled


def _compile_checked_gat_pattern(value: str) -> re.Pattern[str]:
    if _UNBOUNDED_QUANTIFIER.search(value):
        raise ValueError("gat_pattern must not contain unbounded quantifiers")
    try:
        compiled = re.compile(value)
    except re.error as error:
        raise ValueError(f"invalid regular expression: {error}") from None
    if "gat_nominal" not in compiled.groupindex or "gat_real" not in compiled.groupindex:
        raise ValueError("gat_pattern must declare named groups 'gat_nominal' and 'gat_real'")
    if "rate" in compiled.groupindex:
        raise ValueError("gat_pattern must not declare a named group 'rate'")
    return compiled


def _compile_checked_requires_pattern(value: str) -> re.Pattern[str]:
    if _UNBOUNDED_QUANTIFIER.search(value):
        raise ValueError("requires pattern must not contain unbounded quantifiers")
    try:
        return re.compile(value)
    except re.error as error:
        raise ValueError(f"invalid regular expression: {error}") from None


def _compile_checked_discover_pattern(value: str) -> re.Pattern[str]:
    if _UNBOUNDED_QUANTIFIER.search(value):
        raise ValueError("discover_link pattern must not contain unbounded quantifiers")
    try:
        return re.compile(value)
    except re.error as error:
        raise ValueError(f"invalid regular expression: {error}") from None


def _compile_checked_script_pattern(value: str) -> re.Pattern[str]:
    if _UNBOUNDED_QUANTIFIER.search(value):
        raise ValueError("script_pattern must not contain unbounded quantifiers")
    try:
        return re.compile(value)
    except re.error as error:
        raise ValueError(f"invalid regular expression: {error}") from None


def _compile_checked_validity_pattern(value: str) -> re.Pattern[str]:
    if _UNBOUNDED_QUANTIFIER.search(value):
        raise ValueError("valid_until_pattern must not contain unbounded quantifiers")
    try:
        compiled = re.compile(value)
    except re.error as error:
        raise ValueError(f"invalid regular expression: {error}") from None
    if "valid_until" not in compiled.groupindex:
        raise ValueError("valid_until_pattern must declare a named group 'valid_until'")
    return compiled


def _compile_checked_cross_pattern(value: str) -> re.Pattern[str]:
    if _UNBOUNDED_QUANTIFIER.search(value):
        raise ValueError("cross_check pattern must not contain unbounded quantifiers")
    try:
        compiled = re.compile(value)
    except re.error as error:
        raise ValueError(f"invalid regular expression: {error}") from None
    if "rate" not in compiled.groupindex:
        raise ValueError("cross_check pattern must declare a named group 'rate'")
    return compiled


Sha256Hex = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]

PatternText = Annotated[NonEmptyText, BeforeValidator(lambda value: _checked_pattern_text(value))]


def _checked_pattern_text(value: str) -> str:
    _compile_checked_pattern(value)
    return value


def _checked_gat_text(value: str) -> str:
    _compile_checked_gat_pattern(value)
    return value


def _checked_requires_text(value: str) -> str:
    _compile_checked_requires_pattern(value)
    return value


def _checked_discover_text(value: str) -> str:
    _compile_checked_discover_pattern(value)
    return value


def _checked_script_text(value: str) -> str:
    _compile_checked_script_pattern(value)
    return value


def _checked_validity_text(value: str) -> str:
    _compile_checked_validity_pattern(value)
    return value


def _checked_cross_text(value: str) -> str:
    _compile_checked_cross_pattern(value)
    return value


GatPattern = Annotated[NonEmptyText, BeforeValidator(_checked_gat_text)]
RequiresPattern = Annotated[NonEmptyText, BeforeValidator(_checked_requires_text)]
DiscoverPattern = Annotated[NonEmptyText, BeforeValidator(_checked_discover_text)]
ValidUntilPattern = Annotated[NonEmptyText, BeforeValidator(_checked_validity_text)]
CrossPattern = Annotated[NonEmptyText, BeforeValidator(_checked_cross_text)]
ScriptPattern = Annotated[NonEmptyText, BeforeValidator(_checked_script_text)]


# "N mil" means N x 1000. Only the word "mil" right after the number counts;
# "mil millones" is another magnitude and is not read as thousands.
_NUMBER = re.compile(
    r"(?P<digits>\d(?:[\d,]*\d)?(?:\.\d+)?)"
    r"(?P<thousands>\s+mil\b(?!\s+mill[oó]n))?"
)
_FORBIDDEN_CONDITION_PATTERNS = (
    re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b"),
    re.compile(
        r"\b\d{1,2}\s+de\s+"
        r"(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|"
        r"octubre|noviembre|diciembre)\s+(?:de\s+|del\s+)?\d{4}\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:19|20)\d{2}\b"),
    re.compile(
        r"(?:calculad[oa]|fecha\s+de\s+c[aá]lculo|vigencia|vigente|folleto|"
        r"p[aá]gina\s+oficial|consultad[oa]|corte)",
        re.IGNORECASE,
    ),
)


def _validate_conditions_text(value: str) -> None:
    for pattern in _FORBIDDEN_CONDITION_PATTERNS:
        if pattern.search(value):
            raise ValueError(
                "conditions must hold only lasting conditions without dates or "
                "calculation/leaflet/page notes"
            )


def _contains_percentage(value: str) -> bool:
    return "%" in value or re.search(r"\bpor\s*ciento\b", value, re.IGNORECASE) is not None


def _pattern_literal_text(pattern: str) -> str:
    """Return the literal text a regex can match, dropping regex syntax."""
    pieces: list[str] = []
    index = 0
    length = len(pattern)
    while index < length:
        char = pattern[index]
        if char == "\\":
            if index + 1 < length:
                nxt = pattern[index + 1]
                if nxt.isdigit() or nxt in "dDsSwWbBAZ":
                    index += 2
                    continue
                pieces.append(nxt)
                index += 2
                continue
            pieces.append(char)
            index += 1
            continue
        if char == "[":
            index += 1
            if index < length and pattern[index] in "^]":
                index += 1
            while index < length:
                if pattern[index] == "\\":
                    index += 2
                    continue
                if pattern[index] == "]":
                    index += 1
                    break
                index += 1
            pieces.append(" ")
            continue
        if char == "{":
            quantifier = re.match(r"\{\d+(?:,\d*)?\}", pattern[index:])
            if quantifier is not None:
                index += quantifier.end()
                pieces.append(" ")
                continue
            pieces.append(char)
            index += 1
            continue
        if char == "(" and pattern.startswith("(?", index):
            named = re.match(r"\(\?P<[^>]+>", pattern[index:])
            if named is not None:
                index += named.end()
                continue
            backref = re.match(r"\(\?P=[^)]+\)", pattern[index:])
            if backref is not None:
                index += backref.end()
                continue
            group = re.match(r"\(\?(?:[:=!]|<[=!])", pattern[index:])
            if group is not None:
                index += group.end()
                continue
            flags = re.match(r"\(\?[aiLmsux-]+\)", pattern[index:])
            if flags is not None:
                index += flags.end()
                continue
        if char in "|?*+":
            pieces.append(" ")
            index += 1
            continue
        pieces.append(char)
        index += 1
    return "".join(pieces)


def _number_value(match: re.Match[str]) -> Decimal:
    value = Decimal(match.group("digits").replace(",", ""))
    return value * 1000 if match.group("thousands") else value


def _numbers_in_text(text: str) -> set[Decimal]:
    return {_number_value(match) for match in _NUMBER.finditer(text)}


def _validate_evidence_numbers(product: SavingsProduct) -> None:
    if product.link_only:
        return
    pattern_texts = [product.pattern or ""]
    if product.gat_pattern is not None:
        pattern_texts.append(product.gat_pattern)
    pattern_texts.extend(product.requires)
    literal_texts = [_pattern_literal_text(item) for item in pattern_texts]
    literals: set[Decimal] = set()
    for literal in literal_texts:
        literals.update(_numbers_in_text(literal))
    conditions_for_check = product.conditions
    combined_literal = " ".join(literal_texts)
    for match in _NUMBER.finditer(conditions_for_check):
        if _number_value(match) not in literals:
            raise ValueError(
                f"condition number {match.group(0)} is not a literal in "
                "pattern/gat_pattern/requires"
            )
    for field_name, amount in (
        ("min_amount", product.min_amount),
        ("max_amount", product.max_amount),
    ):
        if amount is None:
            continue
        if amount in literals:
            continue
        # An exclusive boundary such as "saldo que excede $10,000" is stored as
        # 10000.01; the page still has the literal threshold 10,000.
        if (
            field_name == "min_amount"
            and amount == amount.to_integral_value() + Decimal("0.01")
            and amount - Decimal("0.01") in literals
            and re.search(r"\bexcede\b", product.conditions, re.IGNORECASE)
        ):
            continue
        raise ValueError(f"{field_name} {amount} is not a literal in pattern/gat_pattern/requires")
    if product.term_days is not None:
        term = Decimal(product.term_days)
        if term in literals:
            return
        if product.term_days in (360, 365) and re.search(
            r"\b(?:un\s+a\u00f1o|12\s+meses)\b", combined_literal, re.IGNORECASE
        ):
            return
        # Exact pairs only: a "N meses" or "1 año" label never stands for any other term.
        wording = {90: r"\b3\s+meses\b", 365: r"\b1\s+a\u00f1o\b"}.get(product.term_days)
        if wording and re.search(wording, combined_literal, re.IGNORECASE):
            return
        raise ValueError(
            f"term_days {product.term_days} is not a literal in pattern/gat_pattern/requires"
        )


class SavingsInstitutionKind(StrEnum):
    BANCO = "banco"
    SOFIPO = "sofipo"


class SavingsRateKind(StrEnum):
    FIJA = "fija"
    PROMOCIONAL = "promocional"
    NO_DICE = "no_dice"


class SavingsCompounding(StrEnum):
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    AT_TERM = "at_term"


class SavingsSourceFormat(StrEnum):
    HTML = "html"
    PDF = "pdf"
    JSON = "json"


class SavingsContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SavingsCrossCheck(SavingsContract):
    url: HttpsUrl
    format: SavingsSourceFormat
    pattern: CrossPattern


class SavingsInstitution(SavingsContract):
    id: Identifier
    name: NonEmptyText
    kind: SavingsInstitutionKind
    official_domains: tuple[NonEmptyText, ...]
    official_asset_domains: tuple[NonEmptyText, ...] = ()
    public_url: HttpsUrl
    link_only: bool = False
    link_only_reason: NonEmptyText | None = None

    @model_validator(mode="after")
    def validate_institution(self) -> Self:
        if not self.official_domains:
            raise ValueError("institution must declare at least one official domain")
        normalized = tuple(domain.strip().lower() for domain in self.official_domains)
        if len(set(normalized)) != len(normalized):
            raise ValueError("official_domains must not contain duplicates")
        for domain in normalized:
            if not domain or "/" in domain or ":" in domain or any(c.isspace() for c in domain):
                raise ValueError(f"official domain must be a lowercase hostname: {domain!r}")
        asset_normalized = tuple(domain.strip().lower() for domain in self.official_asset_domains)
        if len(set(asset_normalized)) != len(asset_normalized):
            raise ValueError("official_asset_domains must not contain duplicates")
        for domain in asset_normalized:
            if not domain or "/" in domain or ":" in domain or any(c.isspace() for c in domain):
                raise ValueError(f"official asset domain must be a lowercase hostname: {domain!r}")
            if domain in normalized:
                raise ValueError("official_asset_domains must not repeat an official domain")
        if not _host_matches_domains(url_host(self.public_url), normalized):
            raise ValueError("public_url host must be one of the official domains")
        if self.link_only and self.link_only_reason is None:
            raise ValueError("link_only institution requires link_only_reason")
        if not self.link_only and self.link_only_reason is not None:
            raise ValueError("link_only_reason requires link_only: true")
        return self


def url_host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host.rstrip(".")


def _host_matches_domains(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in domains)


class SavingsDiscoverLink(SavingsContract):
    pattern: DiscoverPattern


class SavingsScriptDocument(SavingsContract):
    """A document the official page names only inside one of its scripts.

    ``url`` is the document's fixed address; ``script_pattern`` must match the whole
    address of exactly one ``<script src>`` of ``source_url``.
    """

    url: HttpsUrl
    script_pattern: ScriptPattern

    @model_validator(mode="after")
    def validate_document_type(self) -> Self:
        if not urlsplit(self.url).path.lower().endswith((".json", ".pdf")):
            raise ValueError("script_document url must be a .json or .pdf document")
        return self


class SavingsContextFingerprints(SavingsContract):
    pattern: Sha256Hex
    gat_pattern: Sha256Hex | None = None
    requires: tuple[Sha256Hex, ...] = ()
    cross_check: Sha256Hex | None = None
    valid_until: Sha256Hex | None = None


class SavingsProduct(SavingsContract):
    id: Identifier
    institution_id: Identifier
    name: NonEmptyText
    term_days: StrictInt | None = Field(default=None, ge=1)
    conditions: NonEmptyText
    min_amount: NonNegativeExactDecimal | None = None
    max_amount: NonNegativeExactDecimal | None = None
    rate_kind: SavingsRateKind
    compounding: SavingsCompounding
    source_url: HttpsUrl
    format: SavingsSourceFormat
    pattern: PatternText | None = None
    gat_pattern: GatPattern | None = None
    requires: tuple[RequiresPattern, ...] = ()
    discover_link: SavingsDiscoverLink | None = None
    script_document: SavingsScriptDocument | None = None
    cross_check: SavingsCrossCheck | None = None
    valid_until_pattern: ValidUntilPattern | None = None
    context_fingerprints: SavingsContextFingerprints | None = None
    expected_warnings: tuple[NonEmptyText, ...] = ()
    guard_until: NonEmptyText | None = None
    link_only: bool = False
    link_only_reason: NonEmptyText | None = None

    @model_validator(mode="after")
    def validate_product(self) -> Self:
        _validate_conditions_text(self.conditions)
        if self.guard_until is not None and _contains_percentage(self.guard_until):
            raise ValueError("guard_until must not contain a percentage")
        for warning in self.expected_warnings:
            if _contains_percentage(warning):
                raise ValueError("expected_warnings must not contain a percentage")
            if warning.casefold() not in self.conditions.casefold():
                raise ValueError("expected_warnings must each appear literally in conditions")
        if self.link_only and self.link_only_reason is None:
            raise ValueError("link_only product requires link_only_reason")
        if not self.link_only and self.link_only_reason is not None:
            raise ValueError("link_only_reason requires link_only: true")
        if not self.link_only and self.pattern is None:
            raise ValueError("a readable product requires pattern")
        if self.link_only and self.pattern is not None:
            raise ValueError("a link_only product must not declare pattern")
        if self.link_only and self.gat_pattern is not None:
            raise ValueError("a link_only product must not declare gat_pattern")
        if self.link_only and self.requires:
            raise ValueError("a link_only product must not declare requires")
        if self.link_only and self.discover_link is not None:
            raise ValueError("a link_only product must not declare discover_link")
        if self.link_only and self.cross_check is not None:
            raise ValueError("a link_only product must not declare cross_check")
        if self.script_document is not None:
            if self.link_only:
                raise ValueError("a link_only product must not declare script_document")
            if self.discover_link is not None:
                raise ValueError("script_document and discover_link are mutually exclusive")
            if self.format is not SavingsSourceFormat.HTML:
                raise ValueError("script_document requires an html source_url format")
        if self.pattern is None:
            if self.context_fingerprints is not None:
                raise ValueError("a link_only product must not declare context_fingerprints")
        else:
            if self.context_fingerprints is None:
                raise ValueError(
                    "a readable product requires context_fingerprints for every evidence passage"
                )
            fingerprints = self.context_fingerprints
            if (fingerprints.gat_pattern is not None) != (self.gat_pattern is not None):
                raise ValueError(
                    "context_fingerprints.gat_pattern must be present exactly when "
                    "gat_pattern is configured"
                )
            if len(fingerprints.requires) != len(self.requires):
                raise ValueError(
                    "context_fingerprints.requires must have one entry per requires passage"
                )
            if (fingerprints.cross_check is not None) != (self.cross_check is not None):
                raise ValueError(
                    "context_fingerprints.cross_check must be present exactly when "
                    "cross_check is configured"
                )
            if (fingerprints.valid_until is not None) != (self.valid_until_pattern is not None):
                raise ValueError(
                    "context_fingerprints.valid_until must be present exactly when "
                    "valid_until_pattern is configured"
                )
        if self.pattern is not None and self.gat_pattern is not None:
            compiled = re.compile(self.pattern)
            if "gat_nominal" in compiled.groupindex or "gat_real" in compiled.groupindex:
                raise ValueError("pattern must not declare GAT groups when gat_pattern is set")
        if self.compounding is SavingsCompounding.AT_TERM and self.term_days is None:
            raise ValueError("at_term compounding requires term_days")
        if (
            self.min_amount is not None
            and self.max_amount is not None
            and self.max_amount < self.min_amount
        ):
            raise ValueError("max_amount must not be below min_amount")
        _validate_evidence_numbers(self)
        return self


class SavingsRatesDocument(SavingsContract):
    schema_version: PositiveVersion
    institutions: tuple[SavingsInstitution, ...]
    products: tuple[SavingsProduct, ...]

    @model_validator(mode="after")
    def validate_cross_references(self) -> Self:
        if self.schema_version != SAVINGS_RATES_SCHEMA_VERSION:
            raise ValueError(
                f"unsupported schema_version {self.schema_version}; "
                f"expected {SAVINGS_RATES_SCHEMA_VERSION}"
            )
        institution_ids = tuple(item.id for item in self.institutions)
        if len(set(institution_ids)) != len(institution_ids):
            duplicates = sorted(
                {item for item in institution_ids if institution_ids.count(item) > 1}
            )
            raise ValueError(f"duplicate institution id: {duplicates[0]}")
        product_ids = tuple(item.id for item in self.products)
        if len(set(product_ids)) != len(product_ids):
            duplicates = sorted({item for item in product_ids if product_ids.count(item) > 1})
            raise ValueError(f"duplicate product id: {duplicates[0]}")
        if not self.institutions:
            raise ValueError("institutions must not be empty")
        if not self.products:
            raise ValueError("products must not be empty")

        by_id = {item.id: item for item in self.institutions}
        for product in self.products:
            institution = by_id.get(product.institution_id)
            if institution is None:
                raise ValueError(
                    f"product {product.id} references unknown institution {product.institution_id}"
                )
            if not _host_matches_domains(
                url_host(product.source_url), institution.official_domains
            ):
                raise ValueError(
                    f"product {product.id} source_url host is outside official domains of "
                    f"{institution.id}"
                )
            if product.script_document is not None and not _host_matches_domains(
                url_host(product.script_document.url), institution.official_asset_domains
            ):
                raise ValueError(
                    f"product {product.id} script_document host is outside official asset "
                    f"domains of {institution.id}"
                )
            if product.cross_check is not None and not _host_matches_domains(
                url_host(product.cross_check.url), institution.official_domains
            ):
                raise ValueError(
                    f"product {product.id} cross_check host is outside official domains of "
                    f"{institution.id}"
                )
        return self

    def institution_by_id(self, institution_id: str) -> SavingsInstitution:
        for institution in self.institutions:
            if institution.id == institution_id:
                return institution
        raise KeyError(institution_id)

    def products_for(self, institution_id: str) -> tuple[SavingsProduct, ...]:
        return tuple(item for item in self.products if item.institution_id == institution_id)


def parse_config_date(value: str) -> date:
    """Parse the date texts used by savings-rate pages and tests."""
    return parse_spanish_date(value)


_MONTHS = {
    "enero": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8,
    "septiembre": 9,
    "setiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12,
}
_SPANISH_DATE = re.compile(
    r"^([0-9]{1,2})\s+de\s+([a-záéíóúü]+)\s+(?:del?\s+)?([0-9]{4})$",
    re.IGNORECASE,
)


def parse_spanish_date(raw: str) -> date:
    text = " ".join(raw.strip().split()).lower()
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    parts = text.split("/")
    if len(parts) == 3 and all(part.isdigit() for part in parts):
        return date(int(parts[2]), int(parts[1]), int(parts[0]))
    match = _SPANISH_DATE.fullmatch(text)
    if match is not None:
        month = _MONTHS.get(match.group(2))
        if month is None:
            raise ValueError(f"unrecognized Spanish month in date: {raw!r}")
        return date(int(match.group(3)), month, int(match.group(1)))
    raise ValueError(f"unrecognized date text: {raw!r}")
