"""Publisher of reviewed YAML definitions into immutable database versions (ADR 0012)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from typing import Final, LiteralString
from uuid import UUID

import psycopg
from psycopg import pq
from pydantic import BaseModel

from mx_bank_monitor.config.models import (
    ConfigBundle,
    InstitutionDefinition,
    MetricDefinition,
    MetricInput,
    SourceDefinition,
    normalize_institution_alias,
)

type DatabaseConnection = psycopg.Connection[tuple[object, ...]]

# Reviewed constants: the YAML names these codes but does not define them.
_REGULATOR: Final = ("cnbv", "Comisión Nacional Bancaria y de Valores", "MX")
_UNITS: Final = (
    ("MXN", "currency", "MXN", Decimal(1)),
    ("ratio", "dimensionless", None, Decimal(1)),
)


class DefinitionPublishError(RuntimeError):
    """The reviewed definitions cannot be published without ambiguity."""


@dataclass(frozen=True, slots=True)
class PublishReport:
    """Counts of definition version rows."""

    inserted: int
    reused: int


def canonical_json(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def definition_hash(snapshot: Mapping[str, object]) -> str:
    return sha256(canonical_json(snapshot).encode("utf-8")).hexdigest()


def _uuid(row: tuple[object, ...] | None) -> UUID:
    if row is None or not isinstance(row[0], UUID):
        raise DefinitionPublishError("the database did not return a definition identity")
    return row[0]


def _snapshot(definition: BaseModel, **extra: object) -> dict[str, object]:
    return {**definition.model_dump(mode="json"), **extra}


def _metric_input_snapshot(declared: MetricInput) -> dict[str, object]:
    item: dict[str, object] = {
        "role": declared.role,
        "canonical_concept_code": declared.canonical_concept_code,
        "reporting_scope_code": declared.reporting_scope_code,
    }
    if declared.institution_code is not None:
        item["institution_code"] = declared.institution_code
    if declared.period_offset_months != 0:
        item["period_offset_months"] = declared.period_offset_months
    return item


def _metric_snapshot(metric: MetricDefinition) -> dict[str, object]:
    snapshot = _snapshot(metric)
    snapshot["inputs"] = [_metric_input_snapshot(item) for item in metric.inputs]
    return snapshot


class _Publisher:
    """One publishing transaction. Counts version rows and nothing else."""

    def __init__(self, connection: DatabaseConnection, git_sha: str) -> None:
        self._connection = connection
        self._git_sha = git_sha
        self.inserted = 0
        self.reused = 0

    def rows(
        self, statement: LiteralString, parameters: Sequence[object] = ()
    ) -> list[tuple[object, ...]]:
        return self._connection.execute(statement, parameters).fetchall()

    def one(
        self, statement: LiteralString, parameters: Sequence[object]
    ) -> tuple[object, ...] | None:
        return self._connection.execute(statement, parameters).fetchone()

    def identity(
        self,
        label: str,
        select: LiteralString,
        insert: LiteralString,
        key: tuple[object, ...],
        attributes: tuple[object, ...] = (),
    ) -> UUID:
        """Return a stable identity whose stored attributes equal ``attributes``.

        ``select`` returns the identifier followed by the attributes.
        """
        row = self.one(select, key)
        if row is None:
            return _uuid(self.one(insert, (*key, *attributes)))
        if row[1:] != attributes:
            raise DefinitionPublishError(f"{label} is published with different attributes")
        return _uuid(row)

    def version(
        self,
        label: str,
        definition_version: int,
        snapshot: dict[str, object],
        published: Sequence[tuple[object, ...]],
        insert: LiteralString,
        parameters: tuple[object, ...],
    ) -> tuple[UUID, bool]:
        """Reuse or insert one version. ``published`` rows are (version, hash, id)."""
        digest = definition_hash(snapshot)
        stored = {row[0]: row for row in published}
        head = max((row[0] for row in published if isinstance(row[0], int)), default=0)
        match = stored.get(definition_version)
        if match is not None:
            if match[1] != digest:
                raise DefinitionPublishError(
                    f"{label} version {definition_version} is published with other content"
                )
            self.reused += 1
            return _uuid((match[2],)), False
        if definition_version < head:
            raise DefinitionPublishError(
                f"{label} version {definition_version} is older than published version {head}"
            )
        self.inserted += 1
        row = self.one(
            insert,
            (*parameters, definition_version, canonical_json(snapshot), digest, self._git_sha),
        )
        return _uuid(row), True


def _require_current(
    label: str, heads: Sequence[tuple[object, ...]], yaml: Mapping[object, int]
) -> None:
    """Every published head must exist in YAML at the same or a later version.

    ``heads`` rows are (identity, highest published version).
    """
    missing = sorted(str(row[0]) for row in heads if row[0] not in yaml)
    if missing:
        raise DefinitionPublishError(f"published {label} missing from YAML: {', '.join(missing)}")
    for identity, version in heads:
        if isinstance(version, int) and yaml[identity] < version:
            raise DefinitionPublishError(
                f"{label} {identity} is version {yaml[identity]} in YAML "
                f"but version {version} is published"
            )


def _publish_constants(publisher: _Publisher) -> UUID:
    code, name, country = _REGULATOR
    regulator_id = publisher.identity(
        f"regulator {code}",
        "select regulator_id, name, country from evidence.regulators where regulator_code = %s",
        "insert into evidence.regulators (regulator_code, name, country) "
        "values (%s, %s, %s) returning regulator_id",
        (code,),
        (name, country),
    )
    for expected in _UNITS:
        unit = publisher.one(
            "select unit_code, dimension, currency_code, multiplier "
            "from registry.measurement_units where unit_code = %s",
            expected[:1],
        )
        if unit is None:
            publisher.rows(
                "insert into registry.measurement_units "
                "(unit_code, dimension, currency_code, multiplier) "
                "values (%s, %s, %s, %s) returning unit_code",
                expected,
            )
        elif unit != expected:
            raise DefinitionPublishError(
                f"unit {expected[0]} is published with different attributes"
            )
    return regulator_id


def _publish_sources(
    publisher: _Publisher, bundle: ConfigBundle, regulator_id: UUID
) -> dict[str, UUID]:
    _require_current(
        "source",
        publisher.rows(
            "select s.source_code, max(v.definition_version) from evidence.sources s "
            "join evidence.source_definition_versions v using (source_id) group by 1"
        ),
        {item.code: item.definition_version for item in bundle.sources.sources},
    )
    identities: dict[str, UUID] = {}
    for source in bundle.sources.sources:
        label = f"source {source.code}"
        if source.regulator_code != _REGULATOR[0]:
            raise DefinitionPublishError(f"{label} names an unreviewed regulator")
        source_id = publisher.identity(
            label,
            "select source_id, regulator_id from evidence.sources where source_code = %s",
            "insert into evidence.sources (source_code, regulator_id) "
            "values (%s, %s) returning source_id",
            (source.code,),
            (regulator_id,),
        )
        identities[source.code] = source_id
        publisher.version(
            label,
            source.definition_version,
            _snapshot(source),
            publisher.rows(
                "select definition_version, config_hash, source_definition_version_id "
                "from evidence.source_definition_versions where source_id = %s",
                (source_id,),
            ),
            "insert into evidence.source_definition_versions "
            "(source_id, label, country, sector, adapter_key, methodological_role, lifecycle, "
            "definition_version, definition_snapshot, config_hash, git_sha) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "returning source_definition_version_id",
            (
                source_id,
                source.label,
                source.country,
                source.sector,
                source.adapter_key,
                source.methodological_role.value,
                source.lifecycle.value,
            ),
        )
    return identities


def _publish_scopes(publisher: _Publisher, bundle: ConfigBundle) -> dict[str, UUID]:
    scopes = bundle.reporting_scopes.reporting_scopes
    _require_current(
        "reporting scope",
        publisher.rows(
            "select s.scope_code, max(v.definition_version) from registry.reporting_scopes s "
            "join registry.reporting_scope_versions v using (reporting_scope_id) group by 1"
        ),
        {item.code: item.definition_version for item in scopes},
    )
    identities: dict[str, UUID] = {}
    for scope in scopes:
        label = f"reporting scope {scope.code}"
        scope_id = publisher.identity(
            label,
            "select reporting_scope_id from registry.reporting_scopes where scope_code = %s",
            "insert into registry.reporting_scopes (scope_code) values (%s) "
            "returning reporting_scope_id",
            (scope.code,),
        )
        identities[scope.code] = scope_id
        publisher.version(
            label,
            scope.definition_version,
            _snapshot(scope),
            publisher.rows(
                "select definition_version, definition_hash, reporting_scope_version_id "
                "from registry.reporting_scope_versions where reporting_scope_id = %s",
                (scope_id,),
            ),
            "insert into registry.reporting_scope_versions "
            "(reporting_scope_id, label, definition, rationale, lifecycle, "
            "definition_version, definition_snapshot, definition_hash, git_sha) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning reporting_scope_version_id",
            (scope_id, scope.label, scope.definition, scope.rationale, scope.lifecycle.value),
        )
    return identities


def _publish_projection(
    publisher: _Publisher,
    label: str,
    stored: Sequence[tuple[object, ...]],
    current: Sequence[tuple[object, ...]],
    insert: LiteralString,
    owner: tuple[UUID, UUID],
) -> None:
    """Keep published effective-dated rows and add only new ones."""
    published = set(stored)
    if published - set(current):
        raise DefinitionPublishError(f"{label} change or drop a published row")
    for row in current:
        if row not in published:
            publisher.rows(insert, (*owner, *row))


def _publish_institution_rows(
    publisher: _Publisher,
    institution: InstitutionDefinition,
    owner: tuple[UUID, UUID],
    regulator_id: UUID,
    sources: Mapping[str, UUID],
) -> None:
    label = f"institution {institution.code}"
    _publish_projection(
        publisher,
        f"{label} registrations",
        publisher.rows(
            "select regulator_id, registration_type, registration_code, valid_from, valid_to "
            "from registry.regulatory_registrations where institution_id = %s",
            owner[:1],
        ),
        [
            (
                regulator_id,
                item.registration_type,
                item.registration_code,
                item.valid_from,
                item.valid_to,
            )
            for item in institution.registrations
        ],
        "insert into registry.regulatory_registrations "
        "(institution_id, institution_definition_version_id, regulator_id, registration_type, "
        "registration_code, valid_from, valid_to) "
        "values (%s, %s, %s, %s, %s, %s, %s) returning regulatory_registration_id",
        owner,
    )
    _publish_projection(
        publisher,
        f"{label} aliases",
        publisher.rows(
            "select source_id, alias_value, normalized_alias, alias_type, valid_from, valid_to "
            "from registry.institution_aliases where institution_id = %s",
            owner[:1],
        ),
        [
            (
                sources[item.source_code],
                item.value,
                normalize_institution_alias(item.value),
                item.alias_type.value,
                item.valid_from,
                item.valid_to,
            )
            for item in institution.aliases
        ],
        "insert into registry.institution_aliases "
        "(institution_id, institution_definition_version_id, source_id, alias_value, "
        "normalized_alias, alias_type, valid_from, valid_to) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s) returning institution_alias_id",
        owner,
    )
    _publish_projection(
        publisher,
        f"{label} cohorts",
        publisher.rows(
            "select cohort_code, valid_from, valid_to, rationale "
            "from registry.institution_cohorts where institution_id = %s",
            owner[:1],
        ),
        [
            (item.cohort_code, item.valid_from, item.valid_to, item.rationale)
            for item in institution.cohorts
        ],
        "insert into registry.institution_cohorts "
        "(institution_id, institution_definition_version_id, cohort_code, valid_from, valid_to, "
        "rationale) values (%s, %s, %s, %s, %s, %s) returning institution_cohort_id",
        owner,
    )


def _publish_institutions(
    publisher: _Publisher, bundle: ConfigBundle, regulator_id: UUID, sources: Mapping[str, UUID]
) -> dict[str, UUID]:
    institutions = bundle.institutions.institutions
    _require_current(
        "institution",
        publisher.rows(
            "select i.institution_code, max(v.definition_version) from registry.institutions i "
            "join registry.institution_definition_versions v using (institution_id) group by 1"
        ),
        {item.code: item.definition_version for item in institutions},
    )
    identities: dict[str, UUID] = {}
    for institution in institutions:
        label = f"institution {institution.code}"
        institution_id = publisher.identity(
            label,
            "select institution_id, country from registry.institutions "
            "where institution_code = %s",
            "insert into registry.institutions (institution_code, country) "
            "values (%s, %s) returning institution_id",
            (institution.code,),
            (institution.country,),
        )
        identities[institution.code] = institution_id
        version_id, is_new = publisher.version(
            label,
            institution.definition_version,
            _snapshot(institution),
            publisher.rows(
                "select definition_version, definition_hash, institution_definition_version_id "
                "from registry.institution_definition_versions where institution_id = %s",
                (institution_id,),
            ),
            "insert into registry.institution_definition_versions "
            "(institution_id, canonical_label, lifecycle, provenance, "
            "definition_version, definition_snapshot, definition_hash, git_sha) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s) "
            "returning institution_definition_version_id",
            (
                institution_id,
                institution.canonical_label,
                institution.lifecycle.value,
                institution.provenance,
            ),
        )
        if is_new:
            _publish_institution_rows(
                publisher, institution, (institution_id, version_id), regulator_id, sources
            )
    return identities


def _publish_regulatory_concepts(
    publisher: _Publisher,
    bundle: ConfigBundle,
    sources: Mapping[str, UUID],
    scopes: Mapping[str, UUID],
) -> dict[tuple[str, str, int], UUID]:
    concepts = bundle.mappings.regulatory_concepts
    current: dict[object, int] = {}
    for item in concepts:
        key = f"{item.source_code}/{item.code}"
        current[key] = max(current.get(key, 0), item.definition_version)
    _require_current(
        "regulatory concept",
        publisher.rows(
            "select s.source_code || '/' || c.external_code, max(c.definition_version) "
            "from registry.regulatory_concepts c join evidence.sources s using (source_id) "
            "group by 1"
        ),
        current,
    )
    identities: dict[tuple[str, str, int], UUID] = {}
    for concept in sorted(concepts, key=lambda item: item.definition_version):
        source_id = sources[concept.source_code]
        concept_id, is_new = publisher.version(
            f"regulatory concept {concept.source_code}/{concept.code}",
            concept.definition_version,
            _snapshot(concept),
            publisher.rows(
                "select definition_version, definition_hash, regulatory_concept_id "
                "from registry.regulatory_concepts where source_id = %s and external_code = %s",
                (source_id, concept.code),
            ),
            "insert into registry.regulatory_concepts "
            "(source_id, external_code, label, definition, lifecycle, valid_from, valid_to, "
            "definition_version, definition_snapshot, definition_hash, git_sha) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "returning regulatory_concept_id",
            (
                source_id,
                concept.code,
                concept.label,
                concept.definition,
                concept.lifecycle.value,
                concept.valid_from,
                concept.valid_to,
            ),
        )
        identities[(concept.source_code, concept.code, concept.definition_version)] = concept_id
        for scope_code in concept.reporting_scope_codes if is_new else ():
            publisher.rows(
                "insert into registry.regulatory_concept_scopes "
                "(regulatory_concept_id, reporting_scope_id) values (%s, %s) "
                "returning regulatory_concept_id",
                (concept_id, scopes[scope_code]),
            )
    return identities


def _publish_canonical_concepts(
    publisher: _Publisher, bundle: ConfigBundle, scopes: Mapping[str, UUID]
) -> dict[str, tuple[UUID, UUID, int]]:
    """Return (concept id, version id, version number) by canonical concept code."""
    concepts = bundle.concepts.concepts
    _require_current(
        "canonical concept",
        publisher.rows(
            "select c.concept_code, max(v.definition_version) from semantic.canonical_concepts c "
            "join semantic.canonical_concept_versions v using (canonical_concept_id) group by 1"
        ),
        {item.code: item.definition_version for item in concepts},
    )
    identities: dict[str, tuple[UUID, UUID, int]] = {}
    for concept in concepts:
        label = f"canonical concept {concept.code}"
        concept_id = publisher.identity(
            label,
            "select canonical_concept_id, data_nature, period_kind, canonical_unit_code "
            "from semantic.canonical_concepts where concept_code = %s",
            "insert into semantic.canonical_concepts "
            "(concept_code, data_nature, period_kind, canonical_unit_code) "
            "values (%s, %s, %s, %s) returning canonical_concept_id",
            (concept.code,),
            (concept.data_nature.value, concept.period_kind.value, concept.canonical_unit_code),
        )
        version_id, is_new = publisher.version(
            label,
            concept.definition_version,
            _snapshot(concept),
            publisher.rows(
                "select definition_version, definition_hash, canonical_concept_version_id "
                "from semantic.canonical_concept_versions where canonical_concept_id = %s",
                (concept_id,),
            ),
            "insert into semantic.canonical_concept_versions "
            "(canonical_concept_id, label, definition, lifecycle, "
            "definition_version, definition_snapshot, definition_hash, git_sha) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s) returning canonical_concept_version_id",
            (concept_id, concept.label, concept.definition, concept.lifecycle.value),
        )
        identities[concept.code] = (concept_id, version_id, concept.definition_version)
        for scope_code in concept.reporting_scope_codes if is_new else ():
            publisher.rows(
                "insert into semantic.canonical_concept_version_scopes "
                "(canonical_concept_version_id, reporting_scope_id) values (%s, %s) "
                "returning reporting_scope_id",
                (version_id, scopes[scope_code]),
            )
    return identities


def _publish_mappings(
    publisher: _Publisher,
    bundle: ConfigBundle,
    scopes: Mapping[str, UUID],
    regulatory: Mapping[tuple[str, str, int], UUID],
    canonical: Mapping[str, tuple[UUID, UUID, int]],
) -> None:
    def key(source: str, code: str, version: int, scope: str, concept: str) -> str:
        return f"{source}/{code}/{version}/{scope}/{concept}"

    current: dict[object, int] = {}
    for item in bundle.mappings.mappings:
        identity = key(
            item.source_code,
            item.regulatory_concept_code,
            item.regulatory_concept_definition_version,
            item.reporting_scope_code,
            item.canonical_concept_code,
        )
        current[identity] = max(current.get(identity, 0), item.definition_version)
    _require_current(
        "mapping",
        publisher.rows(
            "select concat_ws('/', s.source_code, r.external_code, r.definition_version, "
            "p.scope_code, c.concept_code), max(v.definition_version) "
            "from semantic.concept_mappings m "
            "join semantic.concept_mapping_versions v using (concept_mapping_id) "
            "join registry.regulatory_concepts r using (regulatory_concept_id) "
            "join evidence.sources s using (source_id) "
            "join registry.reporting_scopes p on p.reporting_scope_id = m.reporting_scope_id "
            "join semantic.canonical_concepts c "
            "on c.canonical_concept_id = m.canonical_concept_id group by 1"
        ),
        current,
    )
    for mapping in sorted(bundle.mappings.mappings, key=lambda item: item.definition_version):
        regulatory_id = regulatory[
            (
                mapping.source_code,
                mapping.regulatory_concept_code,
                mapping.regulatory_concept_definition_version,
            )
        ]
        scope_id = scopes[mapping.reporting_scope_code]
        concept_id, version_id, concept_version = canonical[mapping.canonical_concept_code]
        label = (
            f"mapping {mapping.source_code}/{mapping.regulatory_concept_code}/"
            f"{mapping.reporting_scope_code}/{mapping.canonical_concept_code}"
        )
        mapping_id = publisher.identity(
            label,
            "select concept_mapping_id from semantic.concept_mappings "
            "where regulatory_concept_id = %s and reporting_scope_id = %s "
            "and canonical_concept_id = %s",
            "insert into semantic.concept_mappings "
            "(regulatory_concept_id, reporting_scope_id, canonical_concept_id) "
            "values (%s, %s, %s) returning concept_mapping_id",
            (regulatory_id, scope_id, concept_id),
        )
        publisher.version(
            label,
            mapping.definition_version,
            # The pin is hashed, so a new canonical version forces a new mapping version.
            _snapshot(mapping, canonical_concept_definition_version=concept_version),
            publisher.rows(
                "select definition_version, definition_hash, concept_mapping_version_id "
                "from semantic.concept_mapping_versions where concept_mapping_id = %s",
                (mapping_id,),
            ),
            "insert into semantic.concept_mapping_versions "
            "(concept_mapping_id, canonical_concept_id, reporting_scope_id, "
            "canonical_concept_version_id, valid_from, valid_to, transformation_key, "
            "comparability, lifecycle, methodology_notes, provenance, "
            "definition_version, definition_snapshot, definition_hash, git_sha) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "returning concept_mapping_version_id",
            (
                mapping_id,
                concept_id,
                scope_id,
                version_id,
                mapping.valid_from,
                mapping.valid_to,
                mapping.transformation_key,
                mapping.comparability.value,
                mapping.lifecycle.value,
                mapping.methodology_notes,
                mapping.provenance,
            ),
        )


def _publish_metrics(
    publisher: _Publisher,
    bundle: ConfigBundle,
    scopes: Mapping[str, UUID],
    institutions: Mapping[str, UUID],
    canonical: Mapping[str, tuple[UUID, UUID, int]],
) -> None:
    current: dict[object, int] = {}
    for item in bundle.metrics.metrics:
        current[item.code] = max(current.get(item.code, 0), item.definition_version)
    _require_current(
        "metric",
        publisher.rows(
            "select d.metric_code, max(v.definition_version) from metrics.metric_definitions d "
            "join metrics.metric_definition_versions v using (metric_definition_id) group by 1"
        ),
        current,
    )
    for metric in sorted(bundle.metrics.metrics, key=lambda item: item.definition_version):
        label = f"metric {metric.code}"
        metric_id = publisher.identity(
            label,
            "select metric_definition_id from metrics.metric_definitions where metric_code = %s",
            "insert into metrics.metric_definitions (metric_code) values (%s) "
            "returning metric_definition_id",
            (metric.code,),
        )
        # The YAML contract guarantees one shared scope under the only rule, `exact`.
        scope_id = scopes[metric.inputs[0].reporting_scope_code]
        version_id, inserted = publisher.version(
            label,
            metric.definition_version,
            _metric_snapshot(metric),
            publisher.rows(
                "select definition_version, definition_hash, metric_definition_version_id "
                "from metrics.metric_definition_versions where metric_definition_id = %s",
                (metric_id,),
            ),
            "insert into metrics.metric_definition_versions "
            "(metric_definition_id, label, methodology_description, lifecycle, "
            "implementation_key, reporting_scope_rule, reporting_scope_id, frequency, "
            "output_unit_code, display_format, display_decimal_places, rounding_mode, "
            "calculation_decimal_places, input_count, "
            "definition_version, definition_snapshot, definition_hash, git_sha) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "returning metric_definition_version_id",
            (
                metric_id,
                metric.label,
                metric.methodology_description,
                metric.lifecycle.value,
                metric.implementation_key,
                metric.reporting_scope_rule.value,
                scope_id,
                metric.frequency.value,
                metric.output.unit_code,
                metric.output.display_format.value,
                metric.output.display_decimal_places,
                metric.rounding.mode.value,
                metric.rounding.calculation_decimal_places,
                len(metric.inputs),
            ),
        )
        if inserted:
            for declared in metric.inputs:
                institution_id = (
                    None
                    if declared.institution_code is None
                    else institutions[declared.institution_code]
                )
                publisher.rows(
                    "insert into metrics.metric_definition_version_inputs "
                    "(metric_definition_version_id, input_role, canonical_concept_id, "
                    "reporting_scope_id, institution_id, period_offset_months) "
                    "values (%s, %s, %s, %s, %s, %s) returning input_role",
                    (
                        version_id,
                        declared.role,
                        canonical[declared.canonical_concept_code][0],
                        scope_id,
                        institution_id,
                        declared.period_offset_months,
                    ),
                )


def metric_definition_hash(metric: MetricDefinition) -> str:
    """Return the hash that publishing this metric definition stores."""
    return definition_hash(_metric_snapshot(metric))


def source_config_hash(source: SourceDefinition) -> str:
    """Return the hash that publishing this source definition stores."""
    return definition_hash(_snapshot(source))


def publish_definitions(
    connection: DatabaseConnection, bundle: ConfigBundle, *, git_sha: str
) -> PublishReport:
    """Publish every reviewed definition in one transaction, or publish nothing."""
    if connection.info.transaction_status != pq.TransactionStatus.IDLE:
        raise DefinitionPublishError("publishing needs a connection without an open transaction")
    publisher = _Publisher(connection, git_sha)
    try:
        with connection.transaction():
            connection.execute(
                "select pg_advisory_xact_lock(hashtextextended('mbm.definitions', 0))"
            )
            regulator_id = _publish_constants(publisher)
            sources = _publish_sources(publisher, bundle, regulator_id)
            scopes = _publish_scopes(publisher, bundle)
            institutions = _publish_institutions(publisher, bundle, regulator_id, sources)
            regulatory = _publish_regulatory_concepts(publisher, bundle, sources, scopes)
            canonical = _publish_canonical_concepts(publisher, bundle, scopes)
            _publish_mappings(publisher, bundle, scopes, regulatory, canonical)
            _publish_metrics(publisher, bundle, scopes, institutions, canonical)
    except psycopg.Error as error:
        raise DefinitionPublishError(
            "the database rejected the definitions; nothing was published "
            f"(SQLSTATE {error.sqlstate or 'none'})"
        ) from None
    return PublishReport(inserted=publisher.inserted, reused=publisher.reused)
