from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from hashlib import sha256
from types import MappingProxyType
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    Strict,
    StrictInt,
    StringConstraints,
    model_validator,
)

CONFIG_SCHEMA_VERSION = 2

Identifier = Annotated[
    str,
    StringConstraints(strict=True, pattern=r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$"),
]
CountryCode = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Z]{2}$")]
MeasurementUnitCode = Annotated[
    str,
    StringConstraints(strict=True, pattern=r"^[A-Za-z][A-Za-z0-9_]*$"),
]
RegulatoryConceptCode = Annotated[
    str,
    StringConstraints(strict=True, pattern=r"^(?:[0-9]{1,32}|[a-z][a-z0-9]*(?:_[a-z0-9]+)*)$"),
]
NonEmptyText = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1)]
PositiveVersion = Annotated[StrictInt, Field(ge=1)]
ContractDate = Annotated[date, Strict()]


class DefinitionLifecycle(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    REVIEW_REQUIRED = "review_required"
    RETIRED = "retired"


class Comparability(StrEnum):
    EXACT = "EXACT"
    HARMONIZED = "HARMONIZED"
    PROXY = "PROXY"
    NOT_COMPARABLE = "NOT_COMPARABLE"


class SourceFormat(StrEnum):
    CSV = "csv"
    XLSX = "xlsx"
    PDF = "pdf"
    ZIP = "zip"


class SourceRole(StrEnum):
    PRIMARY = "primary"
    RECONCILIATION = "reconciliation"
    AUTHORITATIVE_ICAP = "authoritative_icap"


class EndpointKind(StrEnum):
    LANDING_PAGE = "landing_page"
    DOCUMENT_LIBRARY = "document_library"
    ARTIFACT = "artifact"


class AliasType(StrEnum):
    LEGAL_NAME = "legal_name"
    TRADE_NAME = "trade_name"
    SOURCE_LABEL = "source_label"


class ConceptDataNature(StrEnum):
    STOCK = "stock"
    FLOW_YTD = "flow_ytd"


class PeriodKind(StrEnum):
    INSTANT = "instant"
    DURATION = "duration"


class MetricDisplayFormat(StrEnum):
    PERCENT = "percent"


class Frequency(StrEnum):
    MONTHLY = "monthly"


class ReportingScopeRule(StrEnum):
    EXACT = "exact"


class RoundingMode(StrEnum):
    HALF_EVEN = "ROUND_HALF_EVEN"


class PercentileMethod(StrEnum):
    MID_RANK = "mid_rank"


class RankingOrder(StrEnum):
    DESCENDING = "descending"


class RankingTieMethod(StrEnum):
    COMPETITION = "competition"


class DriverMethod(StrEnum):
    MIDPOINT = "midpoint"


class AlertKind(StrEnum):
    PERCENTILE_EXTREME = "percentile_extreme"
    LARGEST_CHANGE = "largest_change"
    MISSING_VALUE = "missing_value"


class SaverAlertRuleKind(StrEnum):
    NICAP_CATEGORY_DROP = "nicap_category_drop"
    ICAP_BELOW_MINIMUM = "icap_below_minimum"
    UNUSUAL_DELINQUENCY_RISE = "unusual_delinquency_rise"
    SOFIPO_MISSING_DATA = "sofipo_missing_data"
    MONTHLY_SUMMARY = "monthly_summary"


def _parse_positive_exact_decimal(value: object) -> Decimal:
    if isinstance(value, Decimal):  # A loaded document that is validated again.
        amount = value
    else:
        if not isinstance(value, str) or not value or value.strip() != value:
            raise ValueError("minimum_amount must be an exact decimal text")
        try:
            amount = Decimal(value)
        except InvalidOperation:
            raise ValueError("minimum_amount must be an exact decimal text") from None
    if not amount.is_finite():
        raise ValueError("minimum_amount must be finite")
    if amount <= 0:
        raise ValueError("minimum_amount must be positive")
    return amount


PositiveExactDecimal = Annotated[Decimal, BeforeValidator(_parse_positive_exact_decimal)]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _duplicate(values: tuple[str, ...]) -> str | None:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            return value
        seen.add(value)
    return None


def _require_unique(values: tuple[str, ...], label: str) -> None:
    duplicate = _duplicate(values)
    if duplicate is not None:
        raise ValueError(f"duplicate {label}: {duplicate}")


def _ranges_overlap(
    left_start: date,
    left_end: date | None,
    right_start: date,
    right_end: date | None,
) -> bool:
    return (left_end is None or right_start <= left_end) and (
        right_end is None or left_start <= right_end
    )


def normalize_institution_alias(value: str) -> str:
    """Canonical alias identity used by editorial overlap validation."""
    return " ".join(value.split()).casefold()


class VersionedDocument(ContractModel):
    schema_version: Annotated[StrictInt, Field(ge=1)]

    @model_validator(mode="after")
    def supported_schema_version(self) -> Self:
        if self.schema_version != CONFIG_SCHEMA_VERSION:
            raise ValueError(
                f"unsupported schema_version {self.schema_version}; "
                f"expected {CONFIG_SCHEMA_VERSION}"
            )
        return self


class ValidityRange(ContractModel):
    valid_from: ContractDate
    valid_to: ContractDate | None = None

    @model_validator(mode="after")
    def ordered_validity(self) -> Self:
        if self.valid_to is not None and self.valid_from > self.valid_to:
            raise ValueError("valid_from must be on or before valid_to")
        return self


class SourceEndpoint(ContractModel):
    kind: EndpointKind
    url: HttpUrl
    artifact_role: Identifier | None = None
    artifact_format: SourceFormat | None = None

    @model_validator(mode="after")
    def artifact_fields_match_kind(self) -> Self:
        if self.kind == EndpointKind.ARTIFACT:
            if self.artifact_role is None:
                raise ValueError("artifact endpoint requires artifact_role")
            if self.artifact_format is None:
                raise ValueError("artifact endpoint requires artifact_format")
        elif {"artifact_role", "artifact_format"} & self.model_fields_set:
            raise ValueError(
                f"{self.kind.value} endpoint must not declare artifact_role or artifact_format"
            )
        return self


class SourceDefinition(ContractModel):
    code: Identifier
    definition_version: PositiveVersion
    label: NonEmptyText
    regulator_code: Identifier
    country: CountryCode
    sector: Identifier
    adapter_key: Identifier
    methodological_role: SourceRole
    formats: tuple[SourceFormat, ...]
    endpoints: tuple[SourceEndpoint, ...]
    reporting_scope_codes: tuple[Identifier, ...]
    lifecycle: DefinitionLifecycle

    @model_validator(mode="after")
    def unique_nested_values(self) -> Self:
        if not self.formats:
            raise ValueError("formats must contain at least one supported format")
        _require_unique(tuple(item.value for item in self.formats), "source format")
        if not self.endpoints:
            raise ValueError("endpoints must contain at least one non-secret URL")
        endpoint_keys = tuple(f"{item.kind.value}:{item.url}" for item in self.endpoints)
        _require_unique(endpoint_keys, "source endpoint")
        artifacts = tuple(item for item in self.endpoints if item.kind == EndpointKind.ARTIFACT)
        _require_unique(
            tuple(item.artifact_role for item in artifacts if item.artifact_role is not None),
            "artifact role",
        )
        for artifact in artifacts:
            if artifact.artifact_format not in self.formats:
                raise ValueError(
                    f"artifact role {artifact.artifact_role} format "
                    f"{artifact.artifact_format} is not declared in source formats"
                )
        if not self.reporting_scope_codes:
            raise ValueError("reporting_scope_codes must not be empty")
        _require_unique(self.reporting_scope_codes, "reporting scope reference")
        return self


class SourcesDocument(VersionedDocument):
    sources: tuple[SourceDefinition, ...]

    @model_validator(mode="after")
    def unique_sources(self) -> Self:
        _require_unique(tuple(item.code for item in self.sources), "source code")
        return self


class RegulatoryRegistration(ValidityRange):
    regulator_code: Identifier
    registration_type: Identifier
    registration_code: NonEmptyText
    source_code: Identifier


class InstitutionAlias(ValidityRange):
    value: NonEmptyText
    alias_type: AliasType
    source_code: Identifier


class CohortMembership(ValidityRange):
    cohort_code: Identifier
    rationale: NonEmptyText


class InstitutionDefinition(ContractModel):
    code: Identifier
    definition_version: PositiveVersion
    canonical_label: NonEmptyText
    country: CountryCode
    lifecycle: DefinitionLifecycle
    provenance: NonEmptyText
    registrations: tuple[RegulatoryRegistration, ...]
    aliases: tuple[InstitutionAlias, ...]
    cohorts: tuple[CohortMembership, ...]


class CohortDefinition(ContractModel):
    code: Identifier
    label: NonEmptyText
    definition: NonEmptyText
    lifecycle: DefinitionLifecycle


class InstitutionsDocument(VersionedDocument):
    cohorts: tuple[CohortDefinition, ...]
    institutions: tuple[InstitutionDefinition, ...]

    @model_validator(mode="after")
    def validate_identity_contracts(self) -> Self:
        _require_unique(tuple(item.code for item in self.cohorts), "cohort code")
        _require_unique(tuple(item.code for item in self.institutions), "institution code")

        known_cohorts = {item.code for item in self.cohorts}
        registrations: list[tuple[str, RegulatoryRegistration]] = []
        aliases: list[tuple[str, InstitutionAlias]] = []
        for institution in self.institutions:
            for index, membership in enumerate(institution.cohorts):
                if membership.cohort_code not in known_cohorts:
                    raise ValueError(
                        f"institution {institution.code} references unknown cohort "
                        f"{membership.cohort_code}"
                    )
                for other_membership in institution.cohorts[index + 1 :]:
                    if (
                        membership.cohort_code == other_membership.cohort_code
                        and _ranges_overlap(
                            membership.valid_from,
                            membership.valid_to,
                            other_membership.valid_from,
                            other_membership.valid_to,
                        )
                    ):
                        raise ValueError(
                            "overlapping cohort membership "
                            f"{membership.cohort_code} for institution {institution.code}"
                        )
            registrations.extend((institution.code, item) for item in institution.registrations)
            aliases.extend((institution.code, item) for item in institution.aliases)

        for index, (institution_code, registration) in enumerate(registrations):
            identity = (
                registration.regulator_code,
                registration.registration_type,
                registration.registration_code,
            )
            for other_code, other in registrations[index + 1 :]:
                other_identity = (
                    other.regulator_code,
                    other.registration_type,
                    other.registration_code,
                )
                if identity == other_identity and _ranges_overlap(
                    registration.valid_from,
                    registration.valid_to,
                    other.valid_from,
                    other.valid_to,
                ):
                    raise ValueError(
                        "duplicate overlapping regulatory registration "
                        f"{registration.regulator_code}/{registration.registration_type}/"
                        f"{registration.registration_code} for institutions "
                        f"{institution_code} and {other_code}"
                    )

        for index, (institution_code, alias) in enumerate(aliases):
            alias_identity = (alias.source_code, normalize_institution_alias(alias.value))
            for other_code, other_alias in aliases[index + 1 :]:
                other_alias_identity = (
                    other_alias.source_code,
                    normalize_institution_alias(other_alias.value),
                )
                if alias_identity == other_alias_identity and _ranges_overlap(
                    alias.valid_from,
                    alias.valid_to,
                    other_alias.valid_from,
                    other_alias.valid_to,
                ):
                    raise ValueError(
                        f"ambiguous overlapping alias {alias.value!r} for institutions "
                        f"{institution_code} and {other_code}"
                    )
        return self


class ReportingScopeDefinition(ContractModel):
    code: Identifier
    definition_version: PositiveVersion
    label: NonEmptyText
    definition: NonEmptyText
    rationale: NonEmptyText
    lifecycle: DefinitionLifecycle


class ReportingScopesDocument(VersionedDocument):
    reporting_scopes: tuple[ReportingScopeDefinition, ...]

    @model_validator(mode="after")
    def unique_scopes(self) -> Self:
        _require_unique(
            tuple(item.code for item in self.reporting_scopes), "reporting scope code"
        )
        if not self.reporting_scopes:
            raise ValueError("reporting_scopes must not be empty")
        return self


class CanonicalConceptDefinition(ContractModel):
    code: Identifier
    definition_version: PositiveVersion
    label: NonEmptyText
    definition: NonEmptyText
    data_nature: ConceptDataNature
    period_kind: PeriodKind
    canonical_unit_code: MeasurementUnitCode
    reporting_scope_codes: tuple[Identifier, ...]
    lifecycle: DefinitionLifecycle

    @model_validator(mode="after")
    def consistent_period_semantics(self) -> Self:
        expected = {
            ConceptDataNature.STOCK: PeriodKind.INSTANT,
            ConceptDataNature.FLOW_YTD: PeriodKind.DURATION,
        }[self.data_nature]
        if self.period_kind != expected:
            raise ValueError(
                f"data_nature {self.data_nature.value} requires period_kind {expected.value}"
            )
        if not self.reporting_scope_codes:
            raise ValueError("reporting_scope_codes must not be empty")
        _require_unique(self.reporting_scope_codes, "reporting scope reference")
        return self


class ConceptsDocument(VersionedDocument):
    concepts: tuple[CanonicalConceptDefinition, ...]

    @model_validator(mode="after")
    def unique_concepts(self) -> Self:
        _require_unique(tuple(item.code for item in self.concepts), "canonical concept code")
        return self


class RegulatoryConceptDefinition(ValidityRange):
    source_code: Identifier
    code: RegulatoryConceptCode
    definition_version: PositiveVersion
    label: NonEmptyText
    definition: NonEmptyText
    reporting_scope_codes: tuple[Identifier, ...]
    lifecycle: DefinitionLifecycle


class MappingDefinition(ValidityRange):
    source_code: Identifier
    regulatory_concept_code: RegulatoryConceptCode
    regulatory_concept_definition_version: PositiveVersion
    canonical_concept_code: Identifier
    reporting_scope_code: Identifier
    definition_version: PositiveVersion
    transformation_key: Identifier | None
    comparability: Comparability
    lifecycle: DefinitionLifecycle
    methodology_notes: NonEmptyText
    provenance: NonEmptyText


class MappingsDocument(VersionedDocument):
    regulatory_concepts: tuple[RegulatoryConceptDefinition, ...]
    mappings: tuple[MappingDefinition, ...]

    @model_validator(mode="after")
    def validate_mapping_versions(self) -> Self:
        regulatory_identities = tuple(
            f"{item.source_code}:{item.code}:{item.definition_version}"
            for item in self.regulatory_concepts
        )
        _require_unique(regulatory_identities, "regulatory concept identity/version")

        identities = tuple(
            ":".join(
                (
                    item.source_code,
                    item.regulatory_concept_code,
                    str(item.regulatory_concept_definition_version),
                    item.canonical_concept_code,
                    item.reporting_scope_code,
                    str(item.definition_version),
                )
            )
            for item in self.mappings
        )
        _require_unique(identities, "mapping identity/version")

        active = [item for item in self.mappings if item.lifecycle == DefinitionLifecycle.ACTIVE]
        for index, mapping in enumerate(active):
            identity = (
                mapping.source_code,
                mapping.regulatory_concept_code,
                str(mapping.regulatory_concept_definition_version),
                mapping.canonical_concept_code,
                mapping.reporting_scope_code,
            )
            for other in active[index + 1 :]:
                other_identity = (
                    other.source_code,
                    other.regulatory_concept_code,
                    str(other.regulatory_concept_definition_version),
                    other.canonical_concept_code,
                    other.reporting_scope_code,
                )
                if identity == other_identity and _ranges_overlap(
                    mapping.valid_from,
                    mapping.valid_to,
                    other.valid_from,
                    other.valid_to,
                ):
                    raise ValueError(
                        "overlapping active mapping ranges for " + "/".join(identity)
                    )
        return self


class MetricInput(ContractModel):
    role: Identifier
    canonical_concept_code: Identifier
    reporting_scope_code: Identifier
    institution_code: Identifier | None = None
    period_offset_months: Annotated[StrictInt, Field(ge=0, le=120)] = 0


class MetricOutput(ContractModel):
    unit_code: MeasurementUnitCode
    display_format: MetricDisplayFormat
    display_decimal_places: Annotated[StrictInt, Field(ge=0, le=12)]


class MetricRounding(ContractModel):
    mode: RoundingMode
    calculation_decimal_places: Annotated[StrictInt, Field(ge=0, le=18)]


class MetricDefinition(ContractModel):
    code: Identifier
    definition_version: PositiveVersion
    label: NonEmptyText
    lifecycle: DefinitionLifecycle
    implementation_key: Identifier | None
    inputs: tuple[MetricInput, ...]
    reporting_scope_rule: ReportingScopeRule
    output: MetricOutput
    frequency: Frequency
    rounding: MetricRounding
    methodology_description: NonEmptyText

    @model_validator(mode="after")
    def validate_inputs_and_implementation(self) -> Self:
        if not self.inputs:
            raise ValueError("metric inputs must not be empty")
        _require_unique(tuple(item.role for item in self.inputs), "metric input role")
        if self.reporting_scope_rule == ReportingScopeRule.EXACT:
            input_scopes = {item.reporting_scope_code for item in self.inputs}
            if len(input_scopes) != 1:
                raise ValueError("exact reporting_scope_rule requires one shared input scope")
        if self.lifecycle == DefinitionLifecycle.ACTIVE and self.implementation_key is None:
            raise ValueError("active metric requires implementation_key")
        return self


class MetricsDocument(VersionedDocument):
    metrics: tuple[MetricDefinition, ...]

    @model_validator(mode="after")
    def unique_metrics(self) -> Self:
        identities = tuple(
            f"{item.code}:{item.definition_version}" for item in self.metrics
        )
        _require_unique(identities, "metric identity/version")
        return self


class PercentileDefinition(ContractModel):
    code: Identifier
    definition_version: PositiveVersion
    label: NonEmptyText
    lifecycle: DefinitionLifecycle
    window_months: Annotated[StrictInt, Field(ge=1, le=120)]
    minimum_observations: Annotated[StrictInt, Field(ge=13)]
    comparability: tuple[Comparability, ...]
    method: PercentileMethod
    methodology_description: NonEmptyText
    metric_codes: tuple[Identifier, ...]

    @model_validator(mode="after")
    def validate_contract(self) -> Self:
        if self.minimum_observations > self.window_months:
            raise ValueError("minimum_observations must not exceed window_months")
        if not self.comparability:
            raise ValueError("comparability must not be empty")
        _require_unique(
            tuple(item.value for item in self.comparability), "comparability class"
        )
        for item in self.comparability:
            if item in (Comparability.PROXY, Comparability.NOT_COMPARABLE):
                raise ValueError(f"percentile comparability cannot include {item.value}")
        if not self.metric_codes:
            raise ValueError("metric_codes must not be empty")
        _require_unique(self.metric_codes, "metric code")
        return self


class RankingDefinition(ContractModel):
    code: Identifier
    definition_version: PositiveVersion
    label: NonEmptyText
    lifecycle: DefinitionLifecycle
    comparability: tuple[Comparability, ...]
    order: RankingOrder
    tie_method: RankingTieMethod
    minimum_banks: Annotated[StrictInt, Field(ge=2)]
    methodology_description: NonEmptyText
    metric_codes: tuple[Identifier, ...]

    @model_validator(mode="after")
    def validate_contract(self) -> Self:
        if not self.comparability:
            raise ValueError("comparability must not be empty")
        _require_unique(
            tuple(item.value for item in self.comparability), "comparability class"
        )
        for item in self.comparability:
            if item in (Comparability.PROXY, Comparability.NOT_COMPARABLE):
                raise ValueError(f"ranking comparability cannot include {item.value}")
        if not self.metric_codes:
            raise ValueError("metric_codes must not be empty")
        _require_unique(self.metric_codes, "metric code")
        return self


# Numerator role, denominator role, and constant of each ratio implementation.
_RATIO_FORMS: Mapping[str, tuple[str, str, int]] = MappingProxyType(
    {
        "loans_to_deposits": ("numerator", "denominator", 0),
        "market_share": ("numerator", "denominator", 0),
        "growth": ("current", "base", -1),
    }
)


class DriverMetricSpec(ContractModel):
    metric_code: Identifier
    numerator_role: Identifier
    denominator_role: Identifier
    constant_offset: StrictInt = 0

    @model_validator(mode="after")
    def distinct_roles(self) -> Self:
        if self.numerator_role == self.denominator_role:
            raise ValueError("numerator_role and denominator_role must be different")
        return self


class DriverDefinition(ContractModel):
    code: Identifier
    definition_version: PositiveVersion
    label: NonEmptyText
    lifecycle: DefinitionLifecycle
    method: DriverMethod
    comparability: tuple[Comparability, ...]
    methodology_description: NonEmptyText
    metrics: tuple[DriverMetricSpec, ...]

    @model_validator(mode="after")
    def validate_contract(self) -> Self:
        if not self.comparability:
            raise ValueError("comparability must not be empty")
        _require_unique(
            tuple(item.value for item in self.comparability), "comparability class"
        )
        for item in self.comparability:
            if item in (Comparability.PROXY, Comparability.NOT_COMPARABLE):
                raise ValueError(f"driver comparability cannot include {item.value}")
        if not self.metrics:
            raise ValueError("metrics must not be empty")
        _require_unique(
            tuple(item.metric_code for item in self.metrics), "driver metric code"
        )
        return self


class MinimumAmountMetricSpec(ContractModel):
    metric_code: Identifier
    base_roles: tuple[Identifier, ...]
    base_divisor: Annotated[StrictInt, Field(ge=1)] = 1

    @model_validator(mode="after")
    def validate_base_roles(self) -> Self:
        if not self.base_roles:
            raise ValueError("base_roles must not be empty")
        _require_unique(self.base_roles, "base role")
        return self


class MinimumAmountDefinition(ContractModel):
    code: Identifier
    definition_version: PositiveVersion
    label: NonEmptyText
    lifecycle: DefinitionLifecycle
    minimum_amount: PositiveExactDecimal
    unit_code: MeasurementUnitCode
    methodology_description: NonEmptyText
    metrics: tuple[MinimumAmountMetricSpec, ...]

    @model_validator(mode="after")
    def validate_contract(self) -> Self:
        if not self.metrics:
            raise ValueError("metrics must not be empty")
        _require_unique(
            tuple(item.metric_code for item in self.metrics), "minimum amount metric code"
        )
        return self


class _AlertDefinitionBase(ContractModel):
    code: Identifier
    definition_version: PositiveVersion
    label: NonEmptyText
    lifecycle: DefinitionLifecycle
    comparability: tuple[Comparability, ...]
    methodology_description: NonEmptyText
    metric_codes: tuple[Identifier, ...]

    @model_validator(mode="after")
    def validate_common_contract(self) -> Self:
        if not self.comparability:
            raise ValueError("comparability must not be empty")
        _require_unique(
            tuple(item.value for item in self.comparability), "comparability class"
        )
        for item in self.comparability:
            if item in (Comparability.PROXY, Comparability.NOT_COMPARABLE):
                raise ValueError(f"alert comparability cannot include {item.value}")
        if not self.metric_codes:
            raise ValueError("metric_codes must not be empty")
        _require_unique(self.metric_codes, "metric code")
        return self


class PercentileExtremeAlertDefinition(_AlertDefinitionBase):
    kind: Literal["percentile_extreme"]
    percentile_code: Identifier
    percentile_definition_version: PositiveVersion
    low: Annotated[StrictInt, Field(ge=0, le=100)]
    high: Annotated[StrictInt, Field(ge=0, le=100)]

    @model_validator(mode="after")
    def ordered_thresholds(self) -> Self:
        if self.low >= self.high:
            raise ValueError("low must be less than high")
        return self


class LargestChangeAlertDefinition(_AlertDefinitionBase):
    kind: Literal["largest_change"]
    window_months: Annotated[StrictInt, Field(ge=3, le=120)]
    minimum_changes: Annotated[StrictInt, Field(ge=1)]

    @model_validator(mode="after")
    def valid_change_window(self) -> Self:
        if self.minimum_changes > self.window_months - 2:
            raise ValueError("minimum_changes must not exceed window_months - 2")
        return self


class MissingValueAlertDefinition(_AlertDefinitionBase):
    kind: Literal["missing_value"]


AlertDefinition = Annotated[
    PercentileExtremeAlertDefinition
    | LargestChangeAlertDefinition
    | MissingValueAlertDefinition,
    Field(discriminator="kind"),
]


CategoryNumber = Annotated[str, StringConstraints(strict=True, pattern=r"^[1-4]$")]


class _SaverAlertRuleBase(ContractModel):
    code: Identifier
    definition_version: PositiveVersion
    label: NonEmptyText
    lifecycle: DefinitionLifecycle
    methodology_description: NonEmptyText


class NicapCategoryDropRuleDefinition(_SaverAlertRuleBase):
    kind: Literal["nicap_category_drop"]
    indicator: Identifier
    valid_categories: tuple[CategoryNumber, ...]

    @model_validator(mode="after")
    def validate_categories(self) -> Self:
        if not self.valid_categories:
            raise ValueError("valid_categories must not be empty")
        _require_unique(self.valid_categories, "valid category")
        return self


class IcapBelowMinimumRuleDefinition(_SaverAlertRuleBase):
    kind: Literal["icap_below_minimum"]
    indicator: Identifier
    minimum_percent: PositiveExactDecimal


class UnusualDelinquencyRiseRuleDefinition(_SaverAlertRuleBase):
    kind: Literal["unusual_delinquency_rise"]
    indicator: Identifier
    window_months: Annotated[StrictInt, Field(ge=3, le=120)]
    minimum_changes: Annotated[StrictInt, Field(ge=1)]
    minimum_rise_percentage_points: PositiveExactDecimal

    @model_validator(mode="after")
    def validate_window(self) -> Self:
        if self.minimum_changes > self.window_months - 2:
            raise ValueError("minimum_changes must not exceed window_months - 2")
        return self


class SofipoMissingDataRuleDefinition(_SaverAlertRuleBase):
    kind: Literal["sofipo_missing_data"]
    indicator: Identifier


class MonthlySummaryRuleDefinition(_SaverAlertRuleBase):
    kind: Literal["monthly_summary"]
    indicators: tuple[Identifier, ...]
    icap_note_below_percent: PositiveExactDecimal

    @model_validator(mode="after")
    def validate_indicators(self) -> Self:
        if not self.indicators:
            raise ValueError("indicators must not be empty")
        _require_unique(self.indicators, "summary indicator")
        return self


SaverAlertRuleDefinition = Annotated[
    NicapCategoryDropRuleDefinition
    | IcapBelowMinimumRuleDefinition
    | UnusualDelinquencyRiseRuleDefinition
    | SofipoMissingDataRuleDefinition
    | MonthlySummaryRuleDefinition,
    Field(discriminator="kind"),
]


class SaverAlertsDocument(VersionedDocument):
    excluded_subject_codes: tuple[NonEmptyText, ...] = ()
    rules: tuple[SaverAlertRuleDefinition, ...]

    @model_validator(mode="after")
    def unique_saver_rules(self) -> Self:
        _require_unique(self.excluded_subject_codes, "excluded subject code")
        _require_unique(tuple(item.code for item in self.rules), "saver alert rule code")
        reference = next(
            (
                item.minimum_percent
                for item in self.rules
                if isinstance(item, IcapBelowMinimumRuleDefinition)
                and item.indicator == "bank_icap"
            ),
            None,
        )
        for item in self.rules:
            if isinstance(item, MonthlySummaryRuleDefinition) and "bank_icap" in item.indicators:
                if reference is None:
                    raise ValueError("a digest with bank_icap requires the icap_below_minimum rule")
                if item.icap_note_below_percent <= reference:
                    raise ValueError(
                        "icap_note_below_percent must be greater than minimum_percent"
                    )
        return self


def _require_one_active_per_metric(
    definitions: tuple[PercentileDefinition, ...] | tuple[RankingDefinition, ...], label: str
) -> None:
    active_codes = tuple(
        metric_code
        for item in definitions
        if item.lifecycle is DefinitionLifecycle.ACTIVE
        for metric_code in item.metric_codes
    )
    _require_unique(active_codes, f"metric with an active {label}")


class AnalyticsDocument(VersionedDocument):
    percentiles: tuple[PercentileDefinition, ...]
    rankings: tuple[RankingDefinition, ...]
    drivers: tuple[DriverDefinition, ...]
    alerts: tuple[AlertDefinition, ...]
    minimum_amounts: tuple[MinimumAmountDefinition, ...]

    @model_validator(mode="after")
    def unique_analytics_definitions(self) -> Self:
        _require_unique(tuple(item.code for item in self.percentiles), "percentile code")
        _require_unique(tuple(item.code for item in self.rankings), "ranking code")
        _require_unique(tuple(item.code for item in self.drivers), "driver code")
        _require_unique(tuple(item.code for item in self.alerts), "alert code")
        _require_unique(
            tuple(item.code for item in self.minimum_amounts), "minimum amount code"
        )

        percentiles_by_key = {
            (item.code, item.definition_version): item for item in self.percentiles
        }
        for alert in self.alerts:
            if isinstance(alert, PercentileExtremeAlertDefinition):
                ref_key = (alert.percentile_code, alert.percentile_definition_version)
                percentile = percentiles_by_key.get(ref_key)
                if percentile is None:
                    raise ValueError(
                        f"alert {alert.code} references unknown percentile "
                        f"{alert.percentile_code} v{alert.percentile_definition_version}"
                    )
                if (
                    alert.lifecycle is DefinitionLifecycle.ACTIVE
                    and percentile.lifecycle is not DefinitionLifecycle.ACTIVE
                ):
                    raise ValueError(
                        f"active alert {alert.code} needs an active percentile "
                        f"{percentile.code} v{percentile.definition_version}"
                    )
                if not set(alert.comparability) <= set(percentile.comparability):
                    raise ValueError(
                        f"alert {alert.code} allows a comparability that percentile "
                        f"{percentile.code} v{percentile.definition_version} excludes"
                    )
                covered = set(percentile.metric_codes)
                for metric_code in alert.metric_codes:
                    if metric_code not in covered:
                        raise ValueError(
                            f"alert {alert.code} metric {metric_code} is not covered by "
                            f"percentile {percentile.code} v{percentile.definition_version}"
                        )
        _require_one_active_per_metric(self.percentiles, "percentile")
        _require_one_active_per_metric(self.rankings, "ranking")
        _require_unique(
            tuple(
                spec.metric_code
                for item in self.drivers
                if item.lifecycle is DefinitionLifecycle.ACTIVE
                for spec in item.metrics
            ),
            "metric with an active driver",
        )
        _require_unique(
            tuple(
                spec.metric_code
                for item in self.minimum_amounts
                if item.lifecycle is DefinitionLifecycle.ACTIVE
                for spec in item.metrics
            ),
            "metric with an active minimum amount",
        )
        return self


def analytics_definition_hash(
    definition: (
        PercentileDefinition
        | RankingDefinition
        | DriverDefinition
        | AlertDefinition
        | MinimumAmountDefinition
    ),
) -> str:
    """Return the canonical SHA-256 digest of a versioned analytics definition."""
    payload = json.dumps(
        definition.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return sha256(payload.encode("utf-8")).hexdigest()


def percentile_definition_hash(definition: PercentileDefinition) -> str:
    """Return the canonical SHA-256 digest of a versioned percentile definition."""
    return analytics_definition_hash(definition)


class ConfigBundle(ContractModel):
    sources: SourcesDocument
    institutions: InstitutionsDocument
    reporting_scopes: ReportingScopesDocument
    concepts: ConceptsDocument
    mappings: MappingsDocument
    metrics: MetricsDocument
    analytics: AnalyticsDocument
    saver_alerts: SaverAlertsDocument

    @property
    def schema_version(self) -> int:
        return CONFIG_SCHEMA_VERSION

    @model_validator(mode="after")
    def validate_cross_references(self) -> Self:
        source_codes = {item.code for item in self.sources.sources}
        institution_codes = {item.code for item in self.institutions.institutions}
        scope_codes = {item.code for item in self.reporting_scopes.reporting_scopes}
        concept_codes = {item.code for item in self.concepts.concepts}
        concept_by_code = {item.code: item for item in self.concepts.concepts}
        regulatory_concepts = {
            (item.source_code, item.code, item.definition_version)
            for item in self.mappings.regulatory_concepts
        }
        regulatory_concept_by_key = {
            (item.source_code, item.code, item.definition_version): item
            for item in self.mappings.regulatory_concepts
        }

        def require_reference(kind: str, value: str, known: set[str], owner: str) -> None:
            if value not in known:
                raise ValueError(f"{owner} references unknown {kind} {value}")

        source_by_code = {item.code: item for item in self.sources.sources}
        for source in self.sources.sources:
            if source.regulator_code != "cnbv":
                raise ValueError(
                    f"source {source.code} regulator {source.regulator_code} is outside the "
                    "Mexico/banca multiple v1 boundary"
                )
            if source.country != "MX":
                raise ValueError(
                    f"source {source.code} country {source.country} is outside the "
                    "Mexico/banca multiple v1 boundary"
                )
            if source.sector != "banca_multiple":
                raise ValueError(
                    f"source {source.code} sector {source.sector} is outside the "
                    "Mexico/banca multiple v1 boundary"
                )
            for scope_code in source.reporting_scope_codes:
                require_reference(
                    "reporting scope", scope_code, scope_codes, f"source {source.code}"
                )

        for concept in self.concepts.concepts:
            for scope_code in concept.reporting_scope_codes:
                require_reference(
                    "reporting scope", scope_code, scope_codes, f"concept {concept.code}"
                )

        for institution in self.institutions.institutions:
            if institution.country != "MX":
                raise ValueError(
                    f"institution {institution.code} country {institution.country} is outside "
                    "the Mexico/banca multiple v1 boundary"
                )
            for registration in institution.registrations:
                require_reference(
                    "source",
                    registration.source_code,
                    source_codes,
                    f"institution {institution.code}",
                )
                source = source_by_code[registration.source_code]
                if registration.regulator_code != source.regulator_code:
                    raise ValueError(
                        f"institution {institution.code} registration regulator "
                        f"{registration.regulator_code} does not match source "
                        f"{registration.source_code} regulator {source.regulator_code}"
                    )
            for alias in institution.aliases:
                require_reference(
                    "source", alias.source_code, source_codes, f"institution {institution.code}"
                )

        for regulatory_concept in self.mappings.regulatory_concepts:
            require_reference(
                "source",
                regulatory_concept.source_code,
                source_codes,
                f"regulatory concept {regulatory_concept.code}",
            )
            for scope_code in regulatory_concept.reporting_scope_codes:
                require_reference(
                    "reporting scope",
                    scope_code,
                    scope_codes,
                    f"regulatory concept {regulatory_concept.code}",
                )

        for mapping in self.mappings.mappings:
            owner = (
                f"mapping {mapping.source_code}/{mapping.regulatory_concept_code}/"
                f"{mapping.regulatory_concept_definition_version}/"
                f"{mapping.canonical_concept_code}/{mapping.reporting_scope_code}/"
                f"{mapping.definition_version}"
            )
            require_reference("source", mapping.source_code, source_codes, owner)
            require_reference(
                "canonical concept", mapping.canonical_concept_code, concept_codes, owner
            )
            require_reference(
                "reporting scope", mapping.reporting_scope_code, scope_codes, owner
            )
            regulatory_key = (
                mapping.source_code,
                mapping.regulatory_concept_code,
                mapping.regulatory_concept_definition_version,
            )
            if regulatory_key not in regulatory_concepts:
                raise ValueError(
                    f"{owner} references unknown regulatory concept "
                    f"{mapping.regulatory_concept_code}/"
                    f"{mapping.regulatory_concept_definition_version}"
                )
            source = source_by_code[mapping.source_code]
            if mapping.reporting_scope_code not in source.reporting_scope_codes:
                raise ValueError(
                    f"{owner} uses scope {mapping.reporting_scope_code} unsupported by source "
                    f"{mapping.source_code}"
                )
            regulatory_concept = regulatory_concept_by_key[regulatory_key]
            if mapping.reporting_scope_code not in regulatory_concept.reporting_scope_codes:
                raise ValueError(
                    f"{owner} uses scope {mapping.reporting_scope_code} unsupported by regulatory "
                    f"concept {mapping.regulatory_concept_code}"
                )
            canonical_concept = concept_by_code[mapping.canonical_concept_code]
            if mapping.reporting_scope_code not in canonical_concept.reporting_scope_codes:
                raise ValueError(
                    f"{owner} uses scope {mapping.reporting_scope_code} unsupported by canonical "
                    f"concept {mapping.canonical_concept_code}"
                )

        for metric in self.metrics.metrics:
            for metric_input in metric.inputs:
                require_reference(
                    "canonical concept",
                    metric_input.canonical_concept_code,
                    concept_codes,
                    f"metric {metric.code} input {metric_input.role}",
                )
                require_reference(
                    "reporting scope",
                    metric_input.reporting_scope_code,
                    scope_codes,
                    f"metric {metric.code} input {metric_input.role}",
                )
                if metric_input.institution_code is not None:
                    require_reference(
                        "institution",
                        metric_input.institution_code,
                        institution_codes,
                        f"metric {metric.code} input {metric_input.role}",
                    )
                concept = concept_by_code[metric_input.canonical_concept_code]
                if metric_input.reporting_scope_code not in concept.reporting_scope_codes:
                    raise ValueError(
                        f"metric {metric.code} input {metric_input.role} uses scope "
                        f"{metric_input.reporting_scope_code} unsupported by canonical concept "
                        f"{metric_input.canonical_concept_code}"
                    )

        metric_codes = {item.code for item in self.metrics.metrics}
        latest_metric_by_code = {
            item.code: item
            for item in sorted(self.metrics.metrics, key=lambda item: item.definition_version)
        }
        for percentile in self.analytics.percentiles:
            for metric_code in percentile.metric_codes:
                require_reference(
                    "metric",
                    metric_code,
                    metric_codes,
                    f"percentile {percentile.code}",
                )
        for ranking in self.analytics.rankings:
            for metric_code in ranking.metric_codes:
                require_reference(
                    "metric",
                    metric_code,
                    metric_codes,
                    f"ranking {ranking.code}",
                )
        for driver in self.analytics.drivers:
            for spec in driver.metrics:
                require_reference(
                    "metric",
                    spec.metric_code,
                    metric_codes,
                    f"driver {driver.code}",
                )
                metric = latest_metric_by_code[spec.metric_code]
                known_roles = {item.role for item in metric.inputs}
                for role_name in (spec.numerator_role, spec.denominator_role):
                    if role_name not in known_roles:
                        raise ValueError(
                            f"driver {driver.code} metric {spec.metric_code} references "
                            f"unknown input role {role_name}"
                        )
                declared = (spec.numerator_role, spec.denominator_role, spec.constant_offset)
                if (
                    metric.implementation_key is not None
                    and _RATIO_FORMS.get(metric.implementation_key) != declared
                ):
                    raise ValueError(
                        f"driver {driver.code} metric {spec.metric_code} does not match the "
                        f"formula of {metric.implementation_key}"
                    )
        for alert in self.analytics.alerts:
            for metric_code in alert.metric_codes:
                require_reference(
                    "metric",
                    metric_code,
                    metric_codes,
                    f"alert {alert.code}",
                )
        for minimum_amount in self.analytics.minimum_amounts:
            for minimum_spec in minimum_amount.metrics:
                require_reference(
                    "metric",
                    minimum_spec.metric_code,
                    metric_codes,
                    f"minimum amount {minimum_amount.code}",
                )
                metric = latest_metric_by_code[minimum_spec.metric_code]
                known_roles = {item.role for item in metric.inputs}
                for role_name in minimum_spec.base_roles:
                    if role_name not in known_roles:
                        raise ValueError(
                            f"minimum amount {minimum_amount.code} metric "
                            f"{minimum_spec.metric_code} references unknown input role "
                            f"{role_name}"
                        )
        return self
