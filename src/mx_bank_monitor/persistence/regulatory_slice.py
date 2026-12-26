"""Persistence for the CNBV three-period regulatory vertical slice (ADR 0012)."""

from __future__ import annotations

import calendar
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date
from decimal import Decimal
from hashlib import sha256
from typing import Final
from uuid import UUID

import psycopg
from psycopg import Connection, pq

from mx_bank_monitor.config.models import SourceDefinition
from mx_bank_monitor.ingestion.artifacts import (
    ArtifactPayload,
    ArtifactStore,
    ArtifactStoreError,
    StoredArtifact,
)
from mx_bank_monitor.ingestion.cnbv_historical_series import (
    ConceptCatalogRow,
    HistoricalSeriesRow,
    InstitutionCatalogRow,
    SourcePeriod,
)
from mx_bank_monitor.ingestion.cnbv_period_window import WINDOW_INSTITUTIONS
from mx_bank_monitor.ingestion.cnbv_portfolio import ArtifactFailure, ObservationOutcome
from mx_bank_monitor.ingestion.cnbv_three_period_slice import (
    THREE_PERIOD_SELECTION,
    parse_three_period_slice,
)
from mx_bank_monitor.ingestion.discovery import (
    CatalogedRelease,
    DiscoveryError,
    ObservedRelease,
    PriorFamilyState,
    ReleaseChange,
    SourceContractError,
    SourceSliceIncompleteError,
    ValidatedArtifact,
    ZipMemberStructure,
    classify_release,
    is_audit_error_code,
    sanitize_summary,
)
from mx_bank_monitor.persistence.definitions import canonical_json, source_config_hash
from mx_bank_monitor.persistence.postgres import CONNECT_TIMEOUT_SECONDS
from mx_bank_monitor.persistence.quality_issues import (
    insert_issue,
    validate_actor_key,
    validate_reason,
)

PARSER_KEY = "cnbv_three_period_slice"
PARSER_VERSION = "1"
POLICY_KEY = "cnbv_slice_clean_root"
POLICY_VERSION = "1"
REGISTRATION_TYPE = "cnbv_institution_code"
AGGREGATE_REGISTRATION_TYPE = "cnbv_aggregate_code"
AGGREGATE_REGISTRATION_TYPES: Final[tuple[str, ...]] = (AGGREGATE_REGISTRATION_TYPE,)
REGISTRATION_TYPES: Final[tuple[str, ...]] = (
    REGISTRATION_TYPE,
    AGGREGATE_REGISTRATION_TYPE,
)
UNIT_CODE = "MXN"
SCOPE_BY_SALDO: dict[str, str] = {
    "130": "individual_legal_entity",
    "133": "bank_with_sofom_er",
}
OPERATIONAL_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "database_failed",
        "internal_error",
        "interrupted",
        "definitions_changed",
        "artifact_retrieval_failed",
        "artifact_transport_failed",
        "artifact_http_status",
        "window_beyond_source",
    }
)

_HISTORICAL_ROLE = "historical_series_data"
_LOCATOR_KIND = "csv"
_VALID_DECISIONS = frozenset({"ACCEPT", "REJECT", "REVOKE"})
_POLICY_ACCEPT_REASON = "Clean root fact accepted by system policy."

type NaturalFactKey = tuple[UUID, UUID, UUID, str, date | None, date, str]


class RegulatorySliceError(RuntimeError):
    """Auditable persistence error carrying a safe error code and summary."""

    def __init__(self, code: str, summary: str) -> None:
        if not is_audit_error_code(code):
            raise ValueError(f"invalid audit error code: {code!r}")
        cleaned = sanitize_summary(summary) or "Regulatory slice operation failed."
        self.code = code
        self.summary = cleaned
        super().__init__(cleaned)


@dataclass(frozen=True, slots=True)
class SliceRunReport:
    ingestion_run_id: UUID
    status: str
    release_identity_hash: str
    facts_inserted: int
    facts_accepted: int
    facts_pending: int
    facts_unchanged: int


@dataclass(frozen=True, slots=True)
class _RunContext:
    ingestion_run_id: UUID
    source_id: UUID
    regulator_id: UUID
    identity_definition_hash: str
    parser_key: str
    parser_version: str


@dataclass(frozen=True, slots=True)
class _EvidenceContext:
    source_release_id: UUID
    change: ReleaseChange
    artifact_id_by_role: dict[str, UUID]


@dataclass(frozen=True, slots=True)
class _FactSliceInput:
    concept_catalog_rows: tuple[ConceptCatalogRow, ...]
    institution_catalog_rows: tuple[InstitutionCatalogRow, ...]
    rows: tuple[HistoricalSeriesRow, ...]
    source_period_max: SourcePeriod
    newest_target_period: SourcePeriod


@dataclass(frozen=True, slots=True)
class _ResolvedConcept:
    concept_id: UUID
    label: str
    valid_from: date
    valid_to: date | None
    period_kind: str


@dataclass(frozen=True, slots=True)
class _RegistrationRow:
    registration_id: UUID
    institution_id: UUID
    registration_code: str
    valid_from: date
    valid_to: date | None


@dataclass(frozen=True, slots=True)
class _ObservedHead:
    reported_fact_id: int
    source_artifact_id: UUID
    artifact_sha256: str
    source_definition_version: int
    parser_key: str
    parser_version: str
    parsed_value: Decimal


@dataclass(frozen=True, slots=True)
class _PlannedFact:
    registration_id: UUID
    concept_id: UUID
    scope_id: UUID
    period_kind: str
    period_start: date | None
    period_end: date
    raw_value: str
    parsed_value: Decimal
    raw_label: str
    locator_json: str
    predecessor: _ObservedHead | None
    supersession_reason: str | None


def period_bounds(period: SourcePeriod, period_kind: str) -> tuple[date | None, date]:
    """Return ``(period_start, period_end)`` for one source month token."""
    last_day = calendar.monthrange(period.year, period.month)[1]
    period_end = date(period.year, period.month, last_day)
    if period_kind == "instant":
        return None, period_end
    if period_kind == "duration":
        return date(period.year, 1, 1), period_end
    raise ValueError(f"unsupported period_kind: {period_kind!r}")


def _advisory_lock_key(source_code: str, family_key: str) -> str:
    return f"mbm.release_family.{source_code}.{family_key}"


def _require_idle_connection(connection: Connection[tuple[object, ...]]) -> None:
    if connection.info.transaction_status != pq.TransactionStatus.IDLE:
        raise RegulatorySliceError(
            "database_failed",
            "Connection must not have an open transaction.",
        )


def _database_summary(message: str, error: psycopg.Error) -> str:
    """Describe a driver error by SQLSTATE only: its text can quote row values."""
    return f"{message} (SQLSTATE {error.sqlstate or 'none'})."


def _as_uuid(value: object) -> UUID:
    if isinstance(value, UUID):
        return value
    raise RegulatorySliceError("internal_error", "Unexpected database identifier type.")


def _as_str(value: object) -> str:
    if isinstance(value, str):
        return value
    raise RegulatorySliceError("internal_error", "Unexpected database text type.")


def _as_int(value: object) -> int:
    if type(value) is int:
        return value
    raise RegulatorySliceError("internal_error", "Unexpected database integer type.")


def _as_date(value: object) -> date:
    if type(value) is date:
        return value
    raise RegulatorySliceError("internal_error", "Unexpected database date type.")


def _as_optional_date(value: object) -> date | None:
    if value is None:
        return None
    return _as_date(value)


def _as_decimal(value: object) -> Decimal:
    if isinstance(value, Decimal):
        return value
    raise RegulatorySliceError("internal_error", "Unexpected database numeric type.")


def _as_json_object(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return value
    raise RegulatorySliceError("internal_error", "Unexpected database JSON object type.")


def _verify_definitions(
    connection: Connection[tuple[object, ...]],
    *,
    source: SourceDefinition,
    source_id: UUID,
    regulator_id: UUID,
) -> str:
    """Require the configured source and active institutions; return the identity hash."""
    version_row = connection.execute(
        """
        select definition_version, lifecycle, config_hash
        from evidence.source_definition_versions
        where source_id = %s
        order by definition_version desc
        limit 1
        """,
        (source_id,),
    ).fetchone()
    if version_row != (source.definition_version, "active", source_config_hash(source)):
        raise RegulatorySliceError(
            "definitions_missing",
            "Active published source definition does not match configuration.",
        )

    identity_rows = connection.execute(
        """
        select distinct on (inst.institution_id)
            inst.institution_code,
            idv.definition_version,
            idv.definition_hash,
            idv.lifecycle
        from registry.regulatory_registrations as reg
        join registry.institutions as inst using (institution_id)
        join registry.institution_definition_versions as idv using (institution_id)
        where reg.regulator_id = %s
          and reg.registration_type = any(%s)
          and reg.registration_code = any(%s)
        order by inst.institution_id, idv.definition_version desc
        """,
        (regulator_id, list(REGISTRATION_TYPES), list(WINDOW_INSTITUTIONS)),
    ).fetchall()
    if any(row[3] != "active" for row in identity_rows):
        raise RegulatorySliceError(
            "registration_unresolved",
            "Institution highest definition version is not active.",
        )
    entries = sorted([_as_str(row[0]), _as_int(row[1]), _as_str(row[2])] for row in identity_rows)
    return sha256(canonical_json(entries).encode("utf-8")).hexdigest()


def _start_run(
    connection: Connection[tuple[object, ...]],
    *,
    source: SourceDefinition,
    git_sha: str,
    trigger_kind: str,
    parser_key: str,
    parser_version: str,
    parameters: Mapping[str, object] | None = None,
    restart_of_ingestion_run_id: UUID | None = None,
) -> _RunContext:
    params_json = canonical_json({} if parameters is None else dict(parameters))
    with connection.transaction():
        connection.execute("set local role service_role")
        source_row = connection.execute(
            """
            select s.source_id, s.regulator_id
            from evidence.sources as s
            join evidence.regulators as r
              on r.regulator_id = s.regulator_id
            where s.source_code = %s
              and r.regulator_code = %s
            """,
            (source.code, source.regulator_code),
        ).fetchone()
        if source_row is None:
            raise RegulatorySliceError(
                "definitions_missing",
                "Published source definition was not found.",
            )
        source_id = _as_uuid(source_row[0])
        regulator_id = _as_uuid(source_row[1])

        identity_hash = _verify_definitions(
            connection, source=source, source_id=source_id, regulator_id=regulator_id
        )

        run_row = connection.execute(
            """
            insert into audit.ingestion_runs (
                source_id,
                source_definition_version,
                trigger_kind,
                parameters,
                parser_implementation_key,
                parser_implementation_version,
                identity_definition_hash,
                git_sha,
                restart_of_ingestion_run_id
            )
            values (%s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)
            returning ingestion_run_id
            """,
            (
                source_id,
                source.definition_version,
                trigger_kind,
                params_json,
                parser_key,
                parser_version,
                identity_hash,
                git_sha,
                restart_of_ingestion_run_id,
            ),
        ).fetchone()
        if run_row is None:
            raise RegulatorySliceError("database_failed", "Failed to create ingestion run.")
        run_id = _as_uuid(run_row[0])

        connection.execute(
            """
            update audit.ingestion_runs
            set status = 'running'
            where ingestion_run_id = %s
            """,
            (run_id,),
        )
    return _RunContext(
        ingestion_run_id=run_id,
        source_id=source_id,
        regulator_id=regulator_id,
        identity_definition_hash=identity_hash,
        parser_key=parser_key,
        parser_version=parser_version,
    )


def _record_observation_failure(
    connection: Connection[tuple[object, ...]],
    run_id: UUID,
    failure: ArtifactFailure,
) -> None:
    with connection.transaction():
        connection.execute("set local role service_role")
        connection.execute(
            """
            insert into audit.ingestion_run_artifacts (
                ingestion_run_id,
                source_artifact_id,
                observed_url,
                final_url,
                observed_at,
                http_status_code,
                http_etag,
                http_last_modified,
                http_content_length,
                result,
                error_code,
                error_summary
            )
            values (%s, null, %s, %s, %s, %s, %s, %s, %s, 'failed', %s, %s)
            """,
            (
                run_id,
                failure.observed_url,
                failure.final_url,
                failure.observed_at,
                failure.http_status_code,
                failure.http_etag,
                failure.http_last_modified,
                failure.http_content_length,
                failure.error_code,
                failure.error_summary,
            ),
        )
        connection.execute(
            """
            update audit.ingestion_runs
            set status = 'failed',
                error_code = %s,
                error_summary = %s
            where ingestion_run_id = %s
            """,
            (failure.error_code, failure.error_summary, run_id),
        )
        if failure.error_code not in OPERATIONAL_ERROR_CODES:
            insert_issue(
                connection,
                code=failure.error_code,
                severity="BLOCKER",
                details={"error_summary": failure.error_summary},
                ingestion_run_id=run_id,
            )


def _store_and_verify_artifacts(
    store: ArtifactStore,
    artifacts: Sequence[ValidatedArtifact],
) -> dict[str, StoredArtifact]:
    put_results: list[tuple[ValidatedArtifact, StoredArtifact]] = []
    try:
        for artifact in artifacts:
            payload = ArtifactPayload(
                content=artifact.content,
                sha256=artifact.sha256,
                byte_length=artifact.byte_length,
                mime_type=artifact.catalog_mime_type,
            )
            result = store.put_if_absent(payload)
            put_results.append((artifact, result.artifact))
        stored_by_role: dict[str, StoredArtifact] = {}
        for artifact, stored in put_results:
            store.verify(stored)
            if stored.sha256 != artifact.sha256 or stored.byte_length != artifact.byte_length:
                raise RegulatorySliceError(
                    "storage_failed",
                    "Stored artifact identity does not match observed bytes.",
                )
            stored_by_role[artifact.artifact_role] = stored
    except RegulatorySliceError:
        raise
    except (ArtifactStoreError, ValueError) as exc:
        raise RegulatorySliceError(
            "storage_failed",
            str(exc) or "Artifact storage failed.",
        ) from exc
    return stored_by_role


def _load_prior_family_state(
    connection: Connection[tuple[object, ...]],
    *,
    source_id: UUID,
    source_code: str,
    family_key: str,
) -> tuple[PriorFamilyState, dict[str, UUID], dict[tuple[UUID, str], UUID]]:
    release_rows = connection.execute(
        """
        select
            r.source_release_id,
            r.release_identity_hash,
            sup.release_identity_hash
        from evidence.source_releases as r
        left join evidence.source_releases as sup
          on sup.source_release_id = r.supersedes_source_release_id
        where r.source_id = %s
          and r.release_family_key = %s
        """,
        (source_id, family_key),
    ).fetchall()

    artifact_rows = connection.execute(
        """
        select
            a.source_release_id,
            a.source_artifact_id,
            a.artifact_role,
            a.sha256
        from evidence.source_artifacts as a
        join evidence.source_releases as r
          on r.source_release_id = a.source_release_id
        where r.source_id = %s
          and r.release_family_key = %s
        order by a.source_release_id, a.artifact_role
        """,
        (source_id, family_key),
    ).fetchall()

    sha_pairs_by_release: dict[UUID, list[tuple[str, str]]] = {}
    artifact_id_by_release_role: dict[tuple[UUID, str], UUID] = {}
    for row in artifact_rows:
        rid = _as_uuid(row[0])
        aid = _as_uuid(row[1])
        role = _as_str(row[2])
        digest = _as_str(row[3])
        sha_pairs_by_release.setdefault(rid, []).append((role, digest))
        artifact_id_by_release_role[(rid, role)] = aid

    release_id_by_identity: dict[str, UUID] = {}
    cataloged: list[CatalogedRelease] = []
    for row in release_rows:
        rid = _as_uuid(row[0])
        identity = _as_str(row[1])
        sup_identity = None if row[2] is None else _as_str(row[2])
        release_id_by_identity[identity] = rid
        pairs = tuple(sorted(sha_pairs_by_release.get(rid, ())))
        cataloged.append(
            CatalogedRelease(
                release_identity_hash=identity,
                supersedes_release_identity_hash=sup_identity,
                artifact_sha256_by_role=pairs,
            )
        )

    prior = PriorFamilyState(
        source_code=source_code,
        release_family_key=family_key,
        releases=tuple(cataloged),
    )
    return prior, release_id_by_identity, artifact_id_by_release_role


def _insert_run_artifact_observations(
    connection: Connection[tuple[object, ...]],
    *,
    ingestion_run_id: UUID,
    release: ObservedRelease,
    artifact_id_by_role: Mapping[str, UUID],
    result_by_role: Mapping[str, str],
) -> None:
    for artifact in release.artifacts:
        connection.execute(
            """
            insert into audit.ingestion_run_artifacts (
                ingestion_run_id,
                source_artifact_id,
                observed_url,
                final_url,
                observed_at,
                http_status_code,
                http_etag,
                http_last_modified,
                http_content_length,
                result,
                error_code,
                error_summary
            )
            values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, null, null)
            """,
            (
                ingestion_run_id,
                artifact_id_by_role[artifact.artifact_role],
                artifact.http.requested_url,
                artifact.http.final_url,
                artifact.http.observed_at,
                artifact.http.status_code,
                artifact.http.etag,
                artifact.http.last_modified,
                artifact.http.content_length,
                result_by_role[artifact.artifact_role],
            ),
        )


def _persist_evidence(
    connection: Connection[tuple[object, ...]],
    *,
    run: _RunContext,
    release: ObservedRelease,
    stored_by_role: dict[str, StoredArtifact],
) -> _EvidenceContext:
    discovered = release.discovered
    lock_key = _advisory_lock_key(discovered.source_code, discovered.release_family_key)
    with connection.transaction():
        connection.execute("set local role service_role")
        connection.execute(
            "select pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(%s, 0))",
            (lock_key,),
        )
        prior, release_id_by_identity, artifact_id_by_release_role = _load_prior_family_state(
            connection,
            source_id=run.source_id,
            source_code=discovered.source_code,
            family_key=discovered.release_family_key,
        )
        classification = classify_release(release, prior)

        if classification.change is ReleaseChange.UNCHANGED:
            source_release_id = release_id_by_identity[classification.release_identity_hash]
            artifact_id_by_role = {
                artifact.artifact_role: artifact_id_by_release_role[
                    (source_release_id, artifact.artifact_role)
                ]
                for artifact in release.artifacts
            }
        else:
            supersedes_id: UUID | None = None
            if classification.change is ReleaseChange.REVISED:
                supersedes_hash = classification.supersedes_release_identity_hash
                if supersedes_hash is None:
                    raise RegulatorySliceError(
                        "lineage_ambiguous",
                        "Revised release is missing its superseded release identity.",
                    )
                supersedes_id = release_id_by_identity[supersedes_hash]

            inserted_release = connection.execute(
                """
                insert into evidence.source_releases (
                    source_id,
                    release_family_key,
                    revision,
                    covered_period_start,
                    covered_period_end,
                    published_at,
                    first_observed_at,
                    release_identity_hash,
                    metadata,
                    supersedes_source_release_id
                )
                values (%s, %s, null, null, null, null, %s, %s, %s::jsonb, %s)
                returning source_release_id
                """,
                (
                    run.source_id,
                    discovered.release_family_key,
                    release.first_observed_at,
                    release.release_identity_hash,
                    canonical_json(release.metadata.to_json_object()),
                    supersedes_id,
                ),
            ).fetchone()
            if inserted_release is None:
                raise RegulatorySliceError("database_failed", "Failed to insert source release.")
            source_release_id = _as_uuid(inserted_release[0])

            artifact_id_by_role = {}
            for artifact in release.artifacts:
                stored = stored_by_role[artifact.artifact_role]
                inserted_artifact = connection.execute(
                    """
                    insert into evidence.source_artifacts (
                        source_release_id,
                        filename,
                        original_url,
                        final_url,
                        mime_type,
                        byte_length,
                        sha256,
                        artifact_role,
                        storage_backend,
                        storage_bucket,
                        storage_key,
                        first_observed_at
                    )
                    values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    returning source_artifact_id
                    """,
                    (
                        source_release_id,
                        artifact.filename,
                        artifact.http.requested_url,
                        artifact.http.final_url,
                        artifact.catalog_mime_type,
                        artifact.byte_length,
                        artifact.sha256,
                        artifact.artifact_role,
                        stored.location.storage_backend.value,
                        stored.location.storage_bucket,
                        stored.location.storage_key,
                        artifact.http.observed_at,
                    ),
                ).fetchone()
                if inserted_artifact is None:
                    raise RegulatorySliceError(
                        "database_failed", "Failed to insert source artifact."
                    )
                artifact_id_by_role[artifact.artifact_role] = _as_uuid(inserted_artifact[0])

        result_by_role = {
            item.artifact_role: item.result.value for item in classification.artifacts
        }
        _insert_run_artifact_observations(
            connection,
            ingestion_run_id=run.ingestion_run_id,
            release=release,
            artifact_id_by_role=artifact_id_by_role,
            result_by_role=result_by_role,
        )

    return _EvidenceContext(
        source_release_id=source_release_id,
        change=classification.change,
        artifact_id_by_role=artifact_id_by_role,
    )


def _resolve_concepts(
    connection: Connection[tuple[object, ...]],
    *,
    source_id: UUID,
    concept_catalog_rows: Sequence[ConceptCatalogRow],
) -> dict[str, _ResolvedConcept]:
    codes = [row.idconcepto for row in concept_catalog_rows]
    rows = connection.execute(
        """
        select distinct on (rc.external_code)
            rc.external_code,
            rc.regulatory_concept_id,
            rc.label,
            rc.lifecycle,
            rc.valid_from,
            rc.valid_to
        from registry.regulatory_concepts as rc
        where rc.source_id = %s
          and rc.external_code = any(%s)
        order by rc.external_code, rc.definition_version desc
        """,
        (source_id, codes),
    ).fetchall()

    raw_by_code: dict[str, tuple[UUID, str, date, date | None]] = {}
    for row in rows:
        code = _as_str(row[0])
        concept_id = _as_uuid(row[1])
        label = _as_str(row[2])
        lifecycle = _as_str(row[3])
        if lifecycle != "active":
            raise RegulatorySliceError(
                "concept_unresolved",
                "Regulatory concept highest definition version is not active.",
            )
        raw_by_code[code] = (concept_id, label, _as_date(row[4]), _as_optional_date(row[5]))

    if set(raw_by_code) != set(codes):
        raise RegulatorySliceError(
            "concept_unresolved",
            "One or more regulatory concepts are missing from the registry.",
        )

    for catalog_row in concept_catalog_rows:
        _, published_label, _, _ = raw_by_code[catalog_row.idconcepto]
        if catalog_row.descripcion != published_label:
            raise RegulatorySliceError(
                "label_mismatch",
                "Source concept catalog label does not match the published regulatory concept.",
            )

    concept_ids = [item[0] for item in raw_by_code.values()]
    # A new concept version has a new key, so its facts would look like new roots and be accepted.
    earlier_version = connection.execute(
        """
        select 1
        from reported.reported_facts as fact
        join registry.regulatory_concepts as rc using (regulatory_concept_id)
        where rc.source_id = %s
          and rc.external_code = any(%s)
          and rc.regulatory_concept_id <> all(%s)
        limit 1
        """,
        (source_id, codes, concept_ids),
    ).fetchone()
    if earlier_version is not None:
        raise RegulatorySliceError(
            "concept_unresolved",
            "Facts exist under an earlier concept version and no continuity rule is defined.",
        )

    mapping_rows = connection.execute(
        """
        select distinct
            cm.regulatory_concept_id,
            cc.data_nature,
            cc.period_kind
        from semantic.concept_mappings as cm
        join semantic.canonical_concepts as cc
          on cc.canonical_concept_id = cm.canonical_concept_id
        cross join lateral (
            select version.lifecycle, version.comparability
            from semantic.concept_mapping_versions as version
            where version.concept_mapping_id = cm.concept_mapping_id
            order by version.definition_version desc
            limit 1
        ) as head
        where cm.regulatory_concept_id = any(%s)
          and head.lifecycle = 'active'
          and head.comparability <> 'NOT_COMPARABLE'
        """,
        (concept_ids,),
    ).fetchall()

    period_kinds_by_concept: dict[UUID, set[str]] = {}
    for row in mapping_rows:
        cid = _as_uuid(row[0])
        data_nature = _as_str(row[1])
        period_kind = _as_str(row[2])
        expected = "duration" if data_nature == "flow_ytd" else "instant"
        if period_kind != expected:
            raise RegulatorySliceError(
                "concept_unresolved",
                "Canonical concept data_nature and period_kind are inconsistent.",
            )
        period_kinds_by_concept.setdefault(cid, set()).add(period_kind)

    resolved: dict[str, _ResolvedConcept] = {}
    for code, (concept_id, label, valid_from, valid_to) in raw_by_code.items():
        kinds = period_kinds_by_concept.get(concept_id, set())
        if len(kinds) != 1:
            raise RegulatorySliceError(
                "concept_unresolved",
                "Regulatory concept needs active mappings with exactly one period_kind.",
            )
        resolved[code] = _ResolvedConcept(
            concept_id=concept_id,
            label=label,
            valid_from=valid_from,
            valid_to=valid_to,
            period_kind=next(iter(kinds)),
        )
    return resolved


def _resolve_scopes(
    connection: Connection[tuple[object, ...]],
    *,
    concept_ids: Sequence[UUID],
    needed_scope_codes: Sequence[str],
) -> tuple[dict[str, UUID], set[tuple[UUID, UUID]]]:
    scope_rows = connection.execute(
        """
        select distinct on (rs.scope_code)
            rs.scope_code,
            rs.reporting_scope_id,
            rsv.lifecycle
        from registry.reporting_scopes as rs
        join registry.reporting_scope_versions as rsv
          on rsv.reporting_scope_id = rs.reporting_scope_id
        where rs.scope_code = any(%s)
        order by rs.scope_code, rsv.definition_version desc
        """,
        (list(needed_scope_codes),),
    ).fetchall()

    scope_id_by_code: dict[str, UUID] = {}
    for row in scope_rows:
        code = _as_str(row[0])
        scope_id = _as_uuid(row[1])
        lifecycle = _as_str(row[2])
        if lifecycle != "active":
            raise RegulatorySliceError(
                "scope_unresolved",
                "Reporting scope highest definition version is not active.",
            )
        scope_id_by_code[code] = scope_id

    if set(scope_id_by_code) != set(needed_scope_codes):
        raise RegulatorySliceError(
            "scope_unresolved",
            "One or more reporting scopes are missing from the registry.",
        )

    pairing_rows = connection.execute(
        """
        select regulatory_concept_id, reporting_scope_id
        from registry.regulatory_concept_scopes
        where regulatory_concept_id = any(%s)
        """,
        (list(concept_ids),),
    ).fetchall()
    pairings = {(_as_uuid(row[0]), _as_uuid(row[1])) for row in pairing_rows}
    return scope_id_by_code, pairings


def _resolve_registrations(
    connection: Connection[tuple[object, ...]],
    *,
    regulator_id: UUID,
) -> dict[str, list[_RegistrationRow]]:
    rows = connection.execute(
        """
        select
            regulatory_registration_id,
            institution_id,
            registration_code,
            valid_from,
            valid_to
        from registry.regulatory_registrations
        where regulator_id = %s
          and registration_type = any(%s)
          and registration_code = any(%s)
        """,
        (regulator_id, list(REGISTRATION_TYPES), list(WINDOW_INSTITUTIONS)),
    ).fetchall()

    by_code: dict[str, list[_RegistrationRow]] = {}
    for row in rows:
        reg = _RegistrationRow(
            registration_id=_as_uuid(row[0]),
            institution_id=_as_uuid(row[1]),
            registration_code=_as_str(row[2]),
            valid_from=_as_date(row[3]),
            valid_to=_as_optional_date(row[4]),
        )
        by_code.setdefault(reg.registration_code, []).append(reg)
    return by_code


def _verify_institution_labels(
    connection: Connection[tuple[object, ...]],
    *,
    source_id: UUID,
    institution_catalog_rows: Sequence[InstitutionCatalogRow],
    institution_ids_by_code: dict[str, set[UUID]],
    observed_utc_date: date,
) -> None:
    all_institution_ids = list({iid for ids in institution_ids_by_code.values() for iid in ids})
    alias_rows = connection.execute(
        """
        select institution_id, alias_value
        from registry.institution_aliases
        where source_id = %s
          and alias_type = 'source_label'
          and validity @> %s::date
          and institution_id = any(%s)
        """,
        (source_id, observed_utc_date, all_institution_ids),
    ).fetchall()

    aliases_by_institution: dict[UUID, set[str]] = {}
    for row in alias_rows:
        aliases_by_institution.setdefault(_as_uuid(row[0]), set()).add(_as_str(row[1]))

    for catalog_row in institution_catalog_rows:
        inst_ids = institution_ids_by_code.get(catalog_row.entidad, set())
        if not inst_ids:
            raise RegulatorySliceError(
                "registration_unresolved",
                "Institution catalog entry has no resolved registration.",
            )
        for inst_id in inst_ids:
            if catalog_row.nombre_entidad not in aliases_by_institution.get(inst_id, set()):
                raise RegulatorySliceError(
                    "label_mismatch",
                    "Institution catalog label does not match an active source_label alias.",
                )


def _load_observed_heads(
    connection: Connection[tuple[object, ...]],
    *,
    source_id: UUID,
    registration_ids: Sequence[UUID],
    concept_ids: Sequence[UUID],
    scope_ids: Sequence[UUID],
    period_ends: Sequence[date],
) -> dict[NaturalFactKey, list[_ObservedHead]]:
    rows = connection.execute(
        """
        select
            reported_fact_id,
            regulatory_registration_id,
            regulatory_concept_id,
            reporting_scope_id,
            period_kind,
            period_start,
            period_end,
            unit_code,
            source_artifact_id,
            source_definition_version,
            parser_implementation_key,
            parser_implementation_version,
            parsed_value,
            (
                select artifact.sha256
                from evidence.source_artifacts as artifact
                where artifact.source_artifact_id = fact.source_artifact_id
            )
        from serving.current_observed_facts as fact
        where source_id = %s
          and regulatory_registration_id = any(%s)
          and regulatory_concept_id = any(%s)
          and reporting_scope_id = any(%s)
          and period_end = any(%s)
          and unit_code = %s
          and dimensions = '{}'::jsonb
        """,
        (
            source_id,
            list(registration_ids),
            list(concept_ids),
            list(scope_ids),
            list(period_ends),
            UNIT_CODE,
        ),
    ).fetchall()

    heads_by_key: dict[NaturalFactKey, list[_ObservedHead]] = {}
    for row in rows:
        key: NaturalFactKey = (
            _as_uuid(row[1]),
            _as_uuid(row[2]),
            _as_uuid(row[3]),
            _as_str(row[4]),
            _as_optional_date(row[5]),
            _as_date(row[6]),
            _as_str(row[7]),
        )
        head = _ObservedHead(
            reported_fact_id=_as_int(row[0]),
            source_artifact_id=_as_uuid(row[8]),
            artifact_sha256=_as_str(row[13]),
            source_definition_version=_as_int(row[9]),
            parser_key=_as_str(row[10]),
            parser_version=_as_str(row[11]),
            parsed_value=_as_decimal(row[12]),
        )
        heads_by_key.setdefault(key, []).append(head)
    return heads_by_key


def _load_artifact_locators(
    connection: Connection[tuple[object, ...]],
    *,
    source_artifact_id: UUID,
) -> dict[str, list[tuple[NaturalFactKey, dict[str, object]]]]:
    rows = connection.execute(
        """
        select
            source_locator,
            regulatory_registration_id,
            regulatory_concept_id,
            reporting_scope_id,
            period_kind,
            period_start,
            period_end,
            unit_code,
            dimensions
        from serving.current_observed_facts
        where source_artifact_id = %s
          and locator_kind = %s
        """,
        (source_artifact_id, _LOCATOR_KIND),
    ).fetchall()

    by_locator: dict[str, list[tuple[NaturalFactKey, dict[str, object]]]] = {}
    for row in rows:
        locator_key = canonical_json(_as_json_object(row[0]))
        natural_key: NaturalFactKey = (
            _as_uuid(row[1]),
            _as_uuid(row[2]),
            _as_uuid(row[3]),
            _as_str(row[4]),
            _as_optional_date(row[5]),
            _as_date(row[6]),
            _as_str(row[7]),
        )
        dimensions = _as_json_object(row[8])
        by_locator.setdefault(locator_key, []).append((natural_key, dimensions))
    return by_locator


def _newest_selected_period() -> SourcePeriod:
    return max(
        (SourcePeriod.parse(raw) for raw in THREE_PERIOD_SELECTION.periods),
        key=lambda item: (item.year, item.month),
    )


def _is_package_eligible(
    source_period_max: SourcePeriod,
    newest_target_period: SourcePeriod,
) -> bool:
    return (
        source_period_max.year,
        source_period_max.month,
    ) > (newest_target_period.year, newest_target_period.month)


def _require_current_release(
    connection: Connection[tuple[object, ...]], source_release_id: UUID
) -> None:
    superseded = connection.execute(
        "select 1 from evidence.source_releases where supersedes_source_release_id = %s",
        (source_release_id,),
    ).fetchone()
    if superseded is not None:
        raise RegulatorySliceError(
            "release_superseded",
            "A newer source snapshot was cataloged while this one was being parsed.",
        )


def _persist_facts_and_finalize(
    connection: Connection[tuple[object, ...]],
    *,
    run: _RunContext,
    evidence: _EvidenceContext,
    release: ObservedRelease,
    fact_slice: _FactSliceInput,
    source: SourceDefinition,
    git_sha: str,
    record_reused_artifacts: bool = False,
) -> SliceRunReport:
    historical_artifact = next(
        (item for item in release.artifacts if item.artifact_role == _HISTORICAL_ROLE),
        None,
    )
    if historical_artifact is None or not isinstance(
        historical_artifact.structure, ZipMemberStructure
    ):
        raise SourceContractError("Observed release is missing the historical ZIP artifact.")
    member_name = historical_artifact.structure.member_name
    historical_artifact_id = evidence.artifact_id_by_role[_HISTORICAL_ROLE]
    observed_at = historical_artifact.http.observed_at
    observed_utc_date = release.first_observed_at.astimezone(UTC).date()
    lock_key = _advisory_lock_key(
        release.discovered.source_code,
        release.discovered.release_family_key,
    )

    with connection.transaction():
        connection.execute("set transaction isolation level read committed")
        connection.execute("set local role service_role")
        if record_reused_artifacts:
            reused = {artifact.artifact_role: "reused" for artifact in release.artifacts}
            _insert_run_artifact_observations(
                connection,
                ingestion_run_id=run.ingestion_run_id,
                release=release,
                artifact_id_by_role=evidence.artifact_id_by_role,
                result_by_role=reused,
            )
        connection.execute(
            "select pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(%s, 0))",
            (lock_key,),
        )

        # Parsing ran without the lock, so another run may have cataloged a newer snapshot.
        _require_current_release(connection, evidence.source_release_id)

        # The publisher takes this lock exclusively, so definitions cannot change from here on.
        connection.execute(
            "select pg_catalog.pg_advisory_xact_lock_shared("
            "pg_catalog.hashtextextended('mbm.definitions', 0))"
        )
        identity_hash = _verify_definitions(
            connection, source=source, source_id=run.source_id, regulator_id=run.regulator_id
        )
        if identity_hash != run.identity_definition_hash:
            raise RegulatorySliceError(
                "definitions_changed",
                "Institution definitions changed while the run was in progress.",
            )

        unit_row = connection.execute(
            "select 1 from registry.measurement_units where unit_code = %s",
            (UNIT_CODE,),
        ).fetchone()
        if unit_row is None:
            raise RegulatorySliceError(
                "definitions_missing",
                "Required measurement unit is missing from the registry.",
            )

        concepts_by_code = _resolve_concepts(
            connection,
            source_id=run.source_id,
            concept_catalog_rows=fact_slice.concept_catalog_rows,
        )

        needed_scope_codes: list[str] = []
        for row in fact_slice.rows:
            scope_code = SCOPE_BY_SALDO.get(row.saldo)
            if scope_code is None:
                raise RegulatorySliceError(
                    "scope_unresolved",
                    "Source saldo code does not map to a registered reporting scope.",
                )
            if scope_code not in needed_scope_codes:
                needed_scope_codes.append(scope_code)

        scope_id_by_code, concept_scope_pairings = _resolve_scopes(
            connection,
            concept_ids=[item.concept_id for item in concepts_by_code.values()],
            needed_scope_codes=needed_scope_codes,
        )

        registrations_by_code = _resolve_registrations(
            connection,
            regulator_id=run.regulator_id,
        )

        resolved_rows: list[
            tuple[
                _RegistrationRow,
                _ResolvedConcept,
                UUID,
                date | None,
                date,
                str,
                Decimal,
                str,
            ]
        ] = []
        institution_ids_by_code: dict[str, set[UUID]] = {}
        period_ends: set[date] = set()
        registration_ids: set[UUID] = set()

        for row in fact_slice.rows:
            if row.valor is None:
                raise SourceSliceIncompleteError("Selected slice row has a blank value.")
            concept = concepts_by_code[row.idconcepto]
            period_start, period_end = period_bounds(row.periodo, concept.period_kind)
            if period_end < concept.valid_from or (
                concept.valid_to is not None and period_end > concept.valid_to
            ):
                raise RegulatorySliceError(
                    "concept_unresolved",
                    "Regulatory concept does not cover the row period end.",
                )

            scope_code = SCOPE_BY_SALDO[row.saldo]
            scope_id = scope_id_by_code[scope_code]
            if (concept.concept_id, scope_id) not in concept_scope_pairings:
                raise RegulatorySliceError(
                    "scope_unresolved",
                    "Regulatory concept is not paired with the resolved reporting scope.",
                )

            matching_regs = [
                reg
                for reg in registrations_by_code.get(row.entidad, ())
                if reg.valid_from <= period_end
                and (reg.valid_to is None or period_end <= reg.valid_to)
            ]
            if len(matching_regs) != 1:
                raise RegulatorySliceError(
                    "registration_unresolved",
                    "Expected exactly one active regulatory registration for the row period end.",
                )
            reg = matching_regs[0]
            institution_ids_by_code.setdefault(row.entidad, set()).add(reg.institution_id)
            registration_ids.add(reg.registration_id)
            period_ends.add(period_end)

            locator_json = canonical_json(
                {
                    "member": member_name,
                    "line": row.line_number,
                    "row": {
                        "sector": row.sector,
                        "idconcepto": row.idconcepto,
                        "entidad": row.entidad,
                        "periodo": row.periodo.raw,
                        "saldo": row.saldo,
                    },
                }
            )
            resolved_rows.append(
                (
                    reg,
                    concept,
                    scope_id,
                    period_start,
                    period_end,
                    row.valor.raw,
                    row.valor.value,
                    locator_json,
                )
            )

        _verify_institution_labels(
            connection,
            source_id=run.source_id,
            institution_catalog_rows=fact_slice.institution_catalog_rows,
            institution_ids_by_code=institution_ids_by_code,
            observed_utc_date=observed_utc_date,
        )

        heads_by_key = _load_observed_heads(
            connection,
            source_id=run.source_id,
            registration_ids=list(registration_ids),
            concept_ids=[item.concept_id for item in concepts_by_code.values()],
            scope_ids=list(scope_id_by_code.values()),
            period_ends=list(period_ends),
        )
        existing_locators = _load_artifact_locators(
            connection,
            source_artifact_id=historical_artifact_id,
        )

        planned: list[_PlannedFact] = []
        facts_unchanged = 0

        for (
            reg,
            concept,
            scope_id,
            period_start,
            period_end,
            raw_value,
            parsed_value,
            locator_json,
        ) in resolved_rows:
            natural_key: NaturalFactKey = (
                reg.registration_id,
                concept.concept_id,
                scope_id,
                concept.period_kind,
                period_start,
                period_end,
                UNIT_CODE,
            )

            for prior_key, prior_dims in existing_locators.get(locator_json, ()):
                if prior_key != natural_key or prior_dims != {}:
                    raise RegulatorySliceError(
                        "identity_conflict",
                        "Source artifact locator already belongs to a different natural fact key.",
                    )

            heads = heads_by_key.get(natural_key, [])
            if len(heads) > 1:
                raise RegulatorySliceError(
                    "lineage_ambiguous",
                    "Multiple current observed heads exist for one natural fact key.",
                )

            if not heads:
                planned.append(
                    _PlannedFact(
                        registration_id=reg.registration_id,
                        concept_id=concept.concept_id,
                        scope_id=scope_id,
                        period_kind=concept.period_kind,
                        period_start=period_start,
                        period_end=period_end,
                        raw_value=raw_value,
                        parsed_value=parsed_value,
                        raw_label=concept.label,
                        locator_json=locator_json,
                        predecessor=None,
                        supersession_reason=None,
                    )
                )
                continue

            head = heads[0]
            if parsed_value == head.parsed_value:
                facts_unchanged += 1
                continue

            if head.artifact_sha256 != historical_artifact.sha256:
                supersession_reason = "SOURCE_REVISION"
            else:
                parser_changed = (run.parser_key, run.parser_version) != (
                    head.parser_key,
                    head.parser_version,
                )
                config_changed = source.definition_version != head.source_definition_version
                if not parser_changed and not config_changed:
                    raise RegulatorySliceError(
                        "determinism_violation",
                        "Same artifact and versions produced a different parsed value.",
                    )
                if head.source_artifact_id != historical_artifact_id:
                    raise RegulatorySliceError(
                        "lineage_ambiguous",
                        "Identical bytes were cataloged again; the correction has no valid type.",
                    )
                supersession_reason = "EXTRACTION_CORRECTION"

            planned.append(
                _PlannedFact(
                    registration_id=reg.registration_id,
                    concept_id=concept.concept_id,
                    scope_id=scope_id,
                    period_kind=concept.period_kind,
                    period_start=period_start,
                    period_end=period_end,
                    raw_value=raw_value,
                    parsed_value=parsed_value,
                    raw_label=concept.label,
                    locator_json=locator_json,
                    predecessor=head,
                    supersession_reason=supersession_reason,
                )
            )

        newest_selected = fact_slice.newest_target_period
        eligible = _is_package_eligible(fact_slice.source_period_max, newest_selected)
        facts_inserted = 0
        facts_accepted = 0

        for item in planned:
            inserted_fact = connection.execute(
                """
                insert into reported.reported_facts (
                    regulatory_registration_id,
                    regulator_id,
                    regulatory_concept_id,
                    source_id,
                    reporting_scope_id,
                    source_artifact_id,
                    source_release_id,
                    ingestion_run_id,
                    source_definition_version,
                    parser_implementation_key,
                    parser_implementation_version,
                    identity_definition_hash,
                    period_kind,
                    period_start,
                    period_end,
                    unit_code,
                    dimensions,
                    raw_value,
                    parsed_value,
                    raw_label,
                    locator_kind,
                    source_locator,
                    first_observed_at,
                    predecessor_reported_fact_id,
                    supersession_reason
                )
                values (
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, '{}'::jsonb,
                    %s, %s, %s, %s, %s::jsonb,
                    %s, %s, %s
                )
                returning reported_fact_id
                """,
                (
                    item.registration_id,
                    run.regulator_id,
                    item.concept_id,
                    run.source_id,
                    item.scope_id,
                    historical_artifact_id,
                    evidence.source_release_id,
                    run.ingestion_run_id,
                    source.definition_version,
                    run.parser_key,
                    run.parser_version,
                    run.identity_definition_hash,
                    item.period_kind,
                    item.period_start,
                    item.period_end,
                    UNIT_CODE,
                    item.raw_value,
                    item.parsed_value,
                    item.raw_label,
                    _LOCATOR_KIND,
                    item.locator_json,
                    observed_at,
                    None if item.predecessor is None else item.predecessor.reported_fact_id,
                    item.supersession_reason,
                ),
            ).fetchone()
            if inserted_fact is None:
                raise RegulatorySliceError("database_failed", "Failed to insert reported fact.")
            fact_id = _as_int(inserted_fact[0])
            facts_inserted += 1

            if item.predecessor is not None:
                assert item.supersession_reason is not None
                pred = item.predecessor
                insert_issue(
                    connection,
                    code=item.supersession_reason.lower(),
                    severity="REVIEW",
                    details={
                        "predecessor_reported_fact_id": pred.reported_fact_id,
                        "successor_reported_fact_id": fact_id,
                        "predecessor_source_artifact_id": str(pred.source_artifact_id),
                        "successor_source_artifact_id": str(historical_artifact_id),
                        "predecessor_parser_key": pred.parser_key,
                        "predecessor_parser_version": pred.parser_version,
                        "successor_parser_key": run.parser_key,
                        "successor_parser_version": run.parser_version,
                        "predecessor_source_definition_version": pred.source_definition_version,
                        "successor_source_definition_version": source.definition_version,
                        "previous_parsed_value": format(pred.parsed_value, "f"),
                        "new_parsed_value": format(item.parsed_value, "f"),
                        "new_raw_value": item.raw_value,
                        "supersession_reason": item.supersession_reason,
                    },
                    ingestion_run_id=run.ingestion_run_id,
                    source_artifact_id=historical_artifact_id,
                    reported_fact_id=fact_id,
                )
            elif eligible:
                connection.execute(
                    """
                    insert into audit.review_decisions (
                        reported_fact_id,
                        decision,
                        decided_at,
                        actor_kind,
                        human_actor_key,
                        policy_implementation_key,
                        policy_implementation_version,
                        policy_git_sha,
                        reason,
                        corrects_review_decision_id
                    )
                    values (
                        %s,
                        'ACCEPT',
                        pg_catalog.clock_timestamp(),
                        'SYSTEM_POLICY',
                        null,
                        %s,
                        %s,
                        %s,
                        %s,
                        null
                    )
                    """,
                    (
                        fact_id,
                        POLICY_KEY,
                        POLICY_VERSION,
                        git_sha,
                        _POLICY_ACCEPT_REASON,
                    ),
                )
                facts_accepted += 1
            else:
                insert_issue(
                    connection,
                    code="package_not_eligible",
                    severity="REVIEW",
                    details={
                        "source_period_max": fact_slice.source_period_max.raw,
                        "newest_selected_period": newest_selected.raw,
                    },
                    ingestion_run_id=run.ingestion_run_id,
                    source_artifact_id=historical_artifact_id,
                    reported_fact_id=fact_id,
                )

        final_status = (
            "no_change"
            if (record_reused_artifacts or evidence.change is ReleaseChange.UNCHANGED)
            and facts_inserted == 0
            else "succeeded"
        )
        connection.execute(
            """
            update audit.ingestion_runs
            set status = %s
            where ingestion_run_id = %s
            """,
            (final_status, run.ingestion_run_id),
        )

    return SliceRunReport(
        ingestion_run_id=run.ingestion_run_id,
        status=final_status,
        release_identity_hash=release.release_identity_hash,
        facts_inserted=facts_inserted,
        facts_accepted=facts_accepted,
        facts_pending=facts_inserted - facts_accepted,
        facts_unchanged=facts_unchanged,
    )


def _mark_run_failed(
    connection: Connection[tuple[object, ...]],
    ingestion_run_id: UUID,
    error_code: str,
    error_summary: str,
    *,
    issue_details: Mapping[str, object] | None = None,
    source_artifact_id: UUID | None = None,
) -> bool:
    """Mark the run failed; return False when that could not be recorded."""
    safe_code = error_code if is_audit_error_code(error_code) else "internal_error"
    safe_summary = sanitize_summary(error_summary) or "Regulatory slice ingestion failed."
    with suppress(Exception):
        if connection.closed:
            # The session can drop during the long upload or parse; the run must still end.
            with psycopg.connect(
                connection.info.dsn,
                password=connection.info.password,
                connect_timeout=CONNECT_TIMEOUT_SECONDS,
                prepare_threshold=None,
            ) as replacement:
                _finish_failed_run(
                    replacement,
                    ingestion_run_id,
                    safe_code,
                    safe_summary,
                    issue_details=issue_details,
                    source_artifact_id=source_artifact_id,
                )
        else:
            _finish_failed_run(
                connection,
                ingestion_run_id,
                safe_code,
                safe_summary,
                issue_details=issue_details,
                source_artifact_id=source_artifact_id,
            )
        return True
    return False


def _finish_failed_run(
    connection: Connection[tuple[object, ...]],
    ingestion_run_id: UUID,
    error_code: str,
    error_summary: str,
    *,
    issue_details: Mapping[str, object] | None = None,
    source_artifact_id: UUID | None = None,
) -> None:
    with connection.transaction():
        connection.execute("set local role service_role")
        connection.execute(
            """
            update audit.ingestion_runs
            set status = 'failed',
                error_code = %s,
                error_summary = %s
            where ingestion_run_id = %s
            """,
            (error_code, error_summary, ingestion_run_id),
        )
        if error_code not in OPERATIONAL_ERROR_CODES:
            details: Mapping[str, object] = (
                {"error_summary": error_summary} if issue_details is None else issue_details
            )
            if source_artifact_id is not None and _has_open_issue(
                connection, error_code, details, source_artifact_id
            ):
                return
            insert_issue(
                connection,
                code=error_code,
                severity="BLOCKER",
                details=details,
                ingestion_run_id=ingestion_run_id,
                source_artifact_id=source_artifact_id,
            )


def _has_open_issue(
    connection: Connection[tuple[object, ...]],
    code: str,
    details: Mapping[str, object],
    source_artifact_id: UUID,
) -> bool:
    """Tell whether the same problem of the same file already waits for a person."""
    row = connection.execute(
        """
        select 1
        from audit.open_quality_issues
        where issue_code = %s
          and source_artifact_id = %s
          and details = %s::jsonb
        limit 1
        """,
        (code, source_artifact_id, canonical_json(details)),
    ).fetchone()
    return row is not None


def ingest_regulatory_slice(
    connection: Connection[tuple[object, ...]],
    outcome: ObservationOutcome,
    store: ArtifactStore,
    *,
    source: SourceDefinition,
    git_sha: str,
    trigger_kind: str = "manual",
) -> SliceRunReport:
    """Persist evidence, reported facts, and policy decisions for one CNBV slice observation."""
    _require_idle_connection(connection)
    parser_key = PARSER_KEY
    parser_version = PARSER_VERSION

    try:
        run = _start_run(
            connection,
            source=source,
            git_sha=git_sha,
            trigger_kind=trigger_kind,
            parser_key=parser_key,
            parser_version=parser_version,
        )
    except RegulatorySliceError:
        raise
    except psycopg.Error as exc:
        raise RegulatorySliceError(
            "database_failed",
            _database_summary("Database failure while starting the regulatory slice run", exc),
        ) from None
    except Exception as exc:
        raise RegulatorySliceError(
            "internal_error",
            "An unexpected internal error occurred while starting the regulatory slice run.",
        ) from exc

    run_finalized = False
    try:
        if outcome.failure is not None:
            try:
                _record_observation_failure(connection, run.ingestion_run_id, outcome.failure)
            except psycopg.Error:
                # Response metadata can break a column limit; the original cause must survive.
                _mark_run_failed(
                    connection,
                    run.ingestion_run_id,
                    outcome.failure.error_code,
                    outcome.failure.error_summary,
                )
            run_finalized = True
            raise RegulatorySliceError("observation_failed", outcome.failure.error_summary)

        release = outcome.release
        if release is None:
            raise RegulatorySliceError(
                "observation_failed",
                "Observation outcome did not include a release.",
            )
        if (
            release.discovered.source_code != source.code
            or release.discovered.source_definition_version != source.definition_version
        ):
            raise SourceContractError(
                "Observed release does not match the configured source definition."
            )

        stored_by_role = _store_and_verify_artifacts(store, release.artifacts)
        evidence = _persist_evidence(
            connection,
            run=run,
            release=release,
            stored_by_role=stored_by_role,
        )
        parsed_slice = parse_three_period_slice(release)
        fact_slice = _FactSliceInput(
            concept_catalog_rows=parsed_slice.concept_catalog_rows,
            institution_catalog_rows=parsed_slice.institution_catalog_rows,
            rows=parsed_slice.rows,
            source_period_max=parsed_slice.source_period_max,
            newest_target_period=_newest_selected_period(),
        )
        report = _persist_facts_and_finalize(
            connection,
            run=run,
            evidence=evidence,
            release=release,
            fact_slice=fact_slice,
            source=source,
            git_sha=git_sha,
        )
        run_finalized = True
        return report
    except RegulatorySliceError as exc:
        if not run_finalized:
            _mark_run_failed(connection, run.ingestion_run_id, exc.code, str(exc))
        raise
    except DiscoveryError as exc:
        code = exc.code if is_audit_error_code(exc.code) else "internal_error"
        summary = sanitize_summary(str(exc)) or "Source discovery or parsing failed."
        if not run_finalized:
            _mark_run_failed(connection, run.ingestion_run_id, code, summary)
        raise RegulatorySliceError(code, summary) from exc
    except psycopg.Error as exc:
        summary = _database_summary("Database failure during regulatory slice ingestion", exc)
        if not run_finalized:
            _mark_run_failed(connection, run.ingestion_run_id, "database_failed", summary)
        raise RegulatorySliceError("database_failed", summary) from None
    except Exception as exc:
        summary = "An unexpected internal error occurred during regulatory slice ingestion."
        if not run_finalized:
            _mark_run_failed(connection, run.ingestion_run_id, "internal_error", summary)
        raise RegulatorySliceError("internal_error", summary) from exc
    except BaseException:
        if not run_finalized:
            _mark_run_failed(
                connection, run.ingestion_run_id, "interrupted", "The run was interrupted."
            )
        raise


def record_human_decision(
    connection: Connection[tuple[object, ...]],
    *,
    reported_fact_id: int,
    decision: str,
    actor_key: str,
    reason: str,
    expected_head_decision_id: int | None,
) -> int:
    """Append one HUMAN review decision when the fact's current head matches expectation."""
    _require_idle_connection(connection)
    if decision not in _VALID_DECISIONS:
        raise RegulatorySliceError("review_conflict", "Unsupported review decision.")
    try:
        validate_actor_key(actor_key)
        trimmed_reason = validate_reason(reason)
    except ValueError as exc:
        raise RegulatorySliceError("review_conflict", str(exc)) from None

    try:
        with connection.transaction():
            connection.execute("set transaction isolation level read committed")
            connection.execute("set local role service_role")
            connection.execute(
                "select pg_catalog.pg_advisory_xact_lock(%s)",
                (reported_fact_id,),
            )
            fact_row = connection.execute(
                """
                select 1
                from reported.reported_facts
                where reported_fact_id = %s
                """,
                (reported_fact_id,),
            ).fetchone()
            if fact_row is None:
                raise RegulatorySliceError("review_conflict", "Reported fact was not found.")

            head_row = connection.execute(
                """
                select review_decision_id, decision
                from audit.review_decisions
                where reported_fact_id = %s
                order by decided_at desc, review_decision_id desc
                limit 1
                """,
                (reported_fact_id,),
            ).fetchone()
            head_id = None if head_row is None else _as_int(head_row[0])
            head_decision = None if head_row is None else _as_str(head_row[1])

            if head_id != expected_head_decision_id:
                raise RegulatorySliceError(
                    "review_conflict",
                    "Expected head review decision does not match the current head.",
                )
            if head_decision == decision:
                raise RegulatorySliceError(
                    "review_conflict",
                    "Fact already has the requested effective review decision.",
                )
            if decision == "REVOKE" and head_decision != "ACCEPT":
                raise RegulatorySliceError(
                    "review_conflict",
                    "REVOKE requires an effective ACCEPT head decision.",
                )
            if decision == "ACCEPT":
                blocker = connection.execute(
                    """
                    select 1
                    from audit.open_quality_issues
                    where reported_fact_id = %s
                      and severity = 'BLOCKER'
                    limit 1
                    """,
                    (reported_fact_id,),
                ).fetchone()
                if blocker is not None:
                    raise RegulatorySliceError(
                        "review_conflict",
                        "Fact has an open BLOCKER quality issue and cannot be accepted.",
                    )

            inserted = connection.execute(
                """
                insert into audit.review_decisions (
                    reported_fact_id,
                    decision,
                    decided_at,
                    actor_kind,
                    human_actor_key,
                    policy_implementation_key,
                    policy_implementation_version,
                    policy_git_sha,
                    reason,
                    corrects_review_decision_id
                )
                values (
                    %s,
                    %s,
                    pg_catalog.clock_timestamp(),
                    'HUMAN',
                    %s,
                    null,
                    null,
                    null,
                    %s,
                    %s
                )
                returning review_decision_id
                """,
                (
                    reported_fact_id,
                    decision,
                    actor_key,
                    trimmed_reason,
                    head_id,
                ),
            ).fetchone()
            if inserted is None:
                raise RegulatorySliceError("database_failed", "Failed to insert review decision.")
            decision_id = _as_int(inserted[0])

            if decision in ("ACCEPT", "REJECT"):
                connection.execute(
                    """
                    insert into audit.quality_issue_resolutions (
                        quality_issue_id,
                        actor_kind,
                        human_actor_key,
                        policy_implementation_key,
                        policy_implementation_version,
                        policy_git_sha,
                        reason,
                        review_decision_id
                    )
                    select
                        issue.quality_issue_id,
                        'HUMAN',
                        %s,
                        null,
                        null,
                        null,
                        %s,
                        %s
                    from audit.open_quality_issues as issue
                    where issue.reported_fact_id = %s
                      and issue.severity = 'REVIEW'
                    """,
                    (actor_key, trimmed_reason, decision_id, reported_fact_id),
                )
            return decision_id
    except RegulatorySliceError:
        raise
    except psycopg.Error as exc:
        raise RegulatorySliceError(
            "database_failed",
            _database_summary("Database failure while recording a review decision", exc),
        ) from None
