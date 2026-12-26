"""Tiny fictitious regulator adapter for multi-regulator readiness tests (ADR 0022).

Test-only code. Uses generic core functions where available (ArtifactStore, discovery identity
and release classification, canonical_json, definition_hash) and writes directly with SQL where
production Python writers are still tied to CNBV (definitions publisher, regulatory slice writer).
"""

from __future__ import annotations

import calendar
import csv
import io
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Final
from uuid import UUID

import psycopg
from psycopg import pq

from mx_bank_monitor.config.models import SourceFormat
from mx_bank_monitor.ingestion.artifacts import ArtifactPayload, ArtifactStore
from mx_bank_monitor.ingestion.discovery import (
    CatalogedRelease,
    CsvTextStructure,
    DiscoveredArtifact,
    DiscoveredRelease,
    HttpObservation,
    ObservedRelease,
    PriorFamilyState,
    ReleaseChange,
    ValidatedArtifact,
    classify_release,
)
from mx_bank_monitor.persistence.definitions import canonical_json, definition_hash

type DatabaseConnection = psycopg.Connection[tuple[object, ...]]

REGULATOR_CODE: Final = "synth_reg"
REGULATOR_NAME: Final = "Synthetic Banking Regulator (Test Only)"
REGULATOR_COUNTRY: Final = "MX"
SOURCE_CODE: Final = "synth_monthly_return"
SOURCE_LABEL: Final = "Synthetic Monthly Return (Test Only)"
RELEASE_FAMILY_KEY: Final = "synth_monthly_balances"
IDENTITY_SCHEME: Final = "synth_monthly_return.observed_artifact_set.v1"
ARTIFACT_ROLE: Final = "monthly_balance_csv"
ARTIFACT_FILENAME: Final = "synth_monthly_return.csv"
ARTIFACT_URL: Final = "https://synth-reg.example.test/returns/synth_monthly_return.csv"
REGISTRATION_TYPE: Final = "synth_institution_code"
SCOPE_CODE: Final = "individual_legal_entity"
UNIT_CODE: Final = "MXN"
PARSER_KEY: Final = "synth_monthly_return_csv"
PARSER_VERSION: Final = "1"
POLICY_KEY: Final = "synth_clean_root"
POLICY_VERSION: Final = "1"
POLICY_ACCEPT_REASON: Final = "Clean synthetic root fact accepted by test policy."
SYNTH_GIT_SHA: Final = "c" * 40
SYNTH_OBSERVED_AT: Final = datetime(2026, 10, 5, 12, 0, 0, tzinfo=UTC)
CSV_HEADER: Final = "reporting_month;bank_reg_code;line_code;currency;amount"
VALID_FROM: Final = date(2022, 1, 1)


@dataclass(frozen=True, slots=True)
class SyntheticBank:
    institution_code: str
    canonical_label: str
    registration_code: str


@dataclass(frozen=True, slots=True)
class SyntheticConcept:
    external_code: str
    label: str
    canonical_concept_code: str


@dataclass(frozen=True, slots=True)
class SyntheticConfig:
    regulator_code: str = REGULATOR_CODE
    regulator_name: str = REGULATOR_NAME
    country: str = REGULATOR_COUNTRY
    source_code: str = SOURCE_CODE
    source_label: str = SOURCE_LABEL
    release_family_key: str = RELEASE_FAMILY_KEY
    identity_scheme: str = IDENTITY_SCHEME
    artifact_url: str = ARTIFACT_URL
    artifact_filename: str = ARTIFACT_FILENAME
    registration_type: str = REGISTRATION_TYPE
    banks: tuple[SyntheticBank, ...] = (
        SyntheticBank("synth_bank_alpha", "Synthetic Bank Alpha (Test Only)", "SYN-01"),
        SyntheticBank("synth_bank_beta", "Synthetic Bank Beta (Test Only)", "SYN-02"),
    )
    concepts: tuple[SyntheticConcept, ...] = (
        SyntheticConcept("SYN_LOANS", "Synthetic Gross Loans", "gross_loans"),
        SyntheticConcept("SYN_DEPOSITS", "Synthetic Traditional Deposits", "traditional_deposits"),
    )


DEFAULT_CONFIG: Final = SyntheticConfig()
DEFAULT_CSV_ROWS: Final[tuple[tuple[str, str, str, str], ...]] = (
    ("2026-05", "SYN-01", "SYN_LOANS", "300000000.00"),
    ("2026-05", "SYN-01", "SYN_DEPOSITS", "400000000.00"),
    ("2026-05", "SYN-02", "SYN_LOANS", "100000000.00"),
    ("2026-05", "SYN-02", "SYN_DEPOSITS", "300000000.00"),
    ("2026-06", "SYN-01", "SYN_LOANS", "450000000.50"),
    ("2026-06", "SYN-01", "SYN_DEPOSITS", "500000000.00"),
    ("2026-06", "SYN-02", "SYN_LOANS", "200000000.00"),
    ("2026-06", "SYN-02", "SYN_DEPOSITS", "300000000.00"),
)


@dataclass(frozen=True, slots=True)
class SyntheticRow:
    institution_code: str
    concept_code: str
    month: str
    period_end: date
    raw_value: str
    amount: Decimal
    locator: dict[str, object]


@dataclass(frozen=True, slots=True)
class SyntheticLoadReport:
    regulator_id: UUID
    source_id: UUID
    source_release_id: UUID
    source_artifact_id: UUID
    ingestion_run_id: UUID
    release_identity_hash: str
    status: str
    facts_inserted: int
    facts_unchanged: int


@dataclass(frozen=True, slots=True)
class _Definitions:
    regulator_id: UUID
    source_id: UUID
    scope_id: UUID
    identity_definition_hash: str
    registration_by_code: dict[str, UUID]
    concept_by_code: dict[str, tuple[UUID, str]]


def build_synthetic_csv(
    rows: Sequence[tuple[str, str, str, str]] = DEFAULT_CSV_ROWS,
) -> bytes:
    """Build a semicolon-delimited in-memory CSV with amounts in MXN."""
    lines = [CSV_HEADER]
    for month, bank_reg_code, line_code, amount in rows:
        lines.append(f"{month};{bank_reg_code};{line_code};{UNIT_CODE};{amount}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _month_end(month: str) -> date:
    parts = month.split("-")
    if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
        raise ValueError(f"invalid synthetic month: {month!r}")
    year, month_num = int(parts[0]), int(parts[1])
    last_day = calendar.monthrange(year, month_num)[1]
    return date(year, month_num, last_day)


def parse_synthetic_csv(
    payload: bytes,
    *,
    filename: str = ARTIFACT_FILENAME,
) -> tuple[SyntheticRow, ...]:
    """Parse the fictitious CSV into rows with exact Decimal amounts and locators."""
    text = payload.decode("utf-8")
    reader = csv.reader(io.StringIO(text), delimiter=";")
    try:
        header = next(reader)
    except StopIteration as exc:
        raise ValueError("synthetic CSV is empty") from exc
    if ";".join(header) != CSV_HEADER:
        raise ValueError("synthetic CSV header does not match expected layout")

    parsed: list[SyntheticRow] = []
    for line_number, fields in enumerate(reader, start=2):
        if len(fields) != 5:
            raise ValueError(f"synthetic CSV line {line_number} has {len(fields)} fields")
        month, reg_code, concept_code, currency, raw_amount = fields
        if currency != UNIT_CODE:
            raise ValueError(f"synthetic CSV line {line_number} currency must be {UNIT_CODE}")
        try:
            amount = Decimal(raw_amount)
        except InvalidOperation as exc:
            raise ValueError(f"synthetic CSV line {line_number} has invalid amount") from exc
        if not amount.is_finite():
            raise ValueError(f"synthetic CSV line {line_number} amount must be finite")
        parsed.append(
            SyntheticRow(
                institution_code=reg_code,
                concept_code=concept_code,
                month=month,
                period_end=_month_end(month),
                raw_value=raw_amount,
                amount=amount,
                locator={
                    "file": filename,
                    "line": line_number,
                    "row": {
                        "reporting_month": month,
                        "bank_reg_code": reg_code,
                        "line_code": concept_code,
                    },
                },
            )
        )
    return tuple(parsed)


def _as_uuid(value: object) -> UUID:
    assert isinstance(value, UUID)
    return value


def _as_str(value: object) -> str:
    assert isinstance(value, str)
    return value


def _as_int(value: object) -> int:
    assert type(value) is int
    return value


def _as_decimal(value: object) -> Decimal:
    assert isinstance(value, Decimal)
    return value


def _ensure_regulator_and_source(
    connection: DatabaseConnection,
    config: SyntheticConfig,
    git_sha: str,
) -> tuple[UUID, UUID]:
    reg_row = connection.execute(
        "select regulator_id, name, country from evidence.regulators where regulator_code = %s",
        (config.regulator_code,),
    ).fetchone()
    if reg_row is None:
        reg_row = connection.execute(
            "insert into evidence.regulators (regulator_code, name, country) "
            "values (%s, %s, %s) returning regulator_id",
            (config.regulator_code, config.regulator_name, config.country),
        ).fetchone()
        assert reg_row is not None
        regulator_id = _as_uuid(reg_row[0])
    else:
        assert (reg_row[1], reg_row[2]) == (config.regulator_name, config.country)
        regulator_id = _as_uuid(reg_row[0])

    src_row = connection.execute(
        "select source_id, regulator_id from evidence.sources where source_code = %s",
        (config.source_code,),
    ).fetchone()
    if src_row is None:
        src_row = connection.execute(
            "insert into evidence.sources (source_code, regulator_id) "
            "values (%s, %s) returning source_id",
            (config.source_code, regulator_id),
        ).fetchone()
        assert src_row is not None
        source_id = _as_uuid(src_row[0])
    else:
        assert src_row[1] == regulator_id
        source_id = _as_uuid(src_row[0])

    src_snapshot: dict[str, object] = {
        "code": config.source_code,
        "definition_version": 1,
        "label": config.source_label,
        "regulator_code": config.regulator_code,
        "country": config.country,
        "sector": "banca_multiple",
        "adapter_key": config.source_code,
        "methodological_role": "primary",
        "formats": ["csv"],
        "reporting_scope_codes": [SCOPE_CODE],
        "lifecycle": "active",
    }
    src_hash = definition_hash(src_snapshot)
    ver_row = connection.execute(
        "select config_hash from evidence.source_definition_versions "
        "where source_id = %s and definition_version = 1",
        (source_id,),
    ).fetchone()
    if ver_row is None:
        connection.execute(
            "insert into evidence.source_definition_versions ("
            "source_id, definition_version, label, country, sector, adapter_key, "
            "methodological_role, lifecycle, definition_snapshot, config_hash, git_sha"
            ") values (%s, 1, %s, %s, 'banca_multiple', %s, 'primary', 'active', "
            "%s::jsonb, %s, %s)",
            (
                source_id,
                config.source_label,
                config.country,
                config.source_code,
                canonical_json(src_snapshot),
                src_hash,
                git_sha,
            ),
        )
    else:
        assert ver_row[0] == src_hash
    return regulator_id, source_id


def _ensure_institutions(
    connection: DatabaseConnection,
    config: SyntheticConfig,
    regulator_id: UUID,
    git_sha: str,
) -> tuple[dict[str, UUID], str]:
    registration_by_code: dict[str, UUID] = {}
    identity_entries: list[list[object]] = []
    for bank in config.banks:
        inst_row = connection.execute(
            "select institution_id, country from registry.institutions "
            "where institution_code = %s",
            (bank.institution_code,),
        ).fetchone()
        if inst_row is None:
            inst_row = connection.execute(
                "insert into registry.institutions (institution_code, country) "
                "values (%s, %s) returning institution_id",
                (bank.institution_code, config.country),
            ).fetchone()
            assert inst_row is not None
            institution_id = _as_uuid(inst_row[0])
        else:
            assert inst_row[1] == config.country
            institution_id = _as_uuid(inst_row[0])

        inst_snapshot: dict[str, object] = {
            "code": bank.institution_code,
            "definition_version": 1,
            "canonical_label": bank.canonical_label,
            "country": config.country,
            "lifecycle": "active",
            "registration_type": config.registration_type,
            "registration_code": bank.registration_code,
        }
        inst_hash = definition_hash(inst_snapshot)
        ver_row = connection.execute(
            "select institution_definition_version_id, definition_hash "
            "from registry.institution_definition_versions "
            "where institution_id = %s and definition_version = 1",
            (institution_id,),
        ).fetchone()
        if ver_row is None:
            ver_row = connection.execute(
                "insert into registry.institution_definition_versions ("
                "institution_id, definition_version, canonical_label, lifecycle, "
                "provenance, definition_snapshot, definition_hash, git_sha"
                ") values (%s, 1, %s, 'active', %s, %s::jsonb, %s, %s) "
                "returning institution_definition_version_id",
                (
                    institution_id,
                    bank.canonical_label,
                    "Synthetic readiness test fixture.",
                    canonical_json(inst_snapshot),
                    inst_hash,
                    git_sha,
                ),
            ).fetchone()
            assert ver_row is not None
            version_id = _as_uuid(ver_row[0])
        else:
            assert ver_row[1] == inst_hash
            version_id = _as_uuid(ver_row[0])

        reg_row = connection.execute(
            "select regulatory_registration_id from registry.regulatory_registrations "
            "where institution_id = %s and regulator_id = %s "
            "and registration_type = %s and registration_code = %s",
            (institution_id, regulator_id, config.registration_type, bank.registration_code),
        ).fetchone()
        if reg_row is None:
            reg_row = connection.execute(
                "insert into registry.regulatory_registrations ("
                "institution_id, institution_definition_version_id, regulator_id, "
                "registration_type, registration_code, valid_from, valid_to"
                ") values (%s, %s, %s, %s, %s, %s, null) "
                "returning regulatory_registration_id",
                (
                    institution_id,
                    version_id,
                    regulator_id,
                    config.registration_type,
                    bank.registration_code,
                    VALID_FROM,
                ),
            ).fetchone()
            assert reg_row is not None
        registration_by_code[bank.registration_code] = _as_uuid(reg_row[0])
        identity_entries.append([bank.institution_code, 1, inst_hash])

    identity_hash = sha256(canonical_json(sorted(identity_entries)).encode("utf-8")).hexdigest()
    return registration_by_code, identity_hash


def _ensure_concepts_and_mappings(
    connection: DatabaseConnection,
    config: SyntheticConfig,
    source_id: UUID,
    scope_id: UUID,
    git_sha: str,
) -> dict[str, tuple[UUID, str]]:
    concept_by_code: dict[str, tuple[UUID, str]] = {}
    for concept in config.concepts:
        canonical_row = connection.execute(
            "select c.canonical_concept_id, v.canonical_concept_version_id, v.definition_version "
            "from semantic.canonical_concepts as c "
            "join semantic.canonical_concept_versions as v using (canonical_concept_id) "
            "where c.concept_code = %s order by v.definition_version desc limit 1",
            (concept.canonical_concept_code,),
        ).fetchone()
        assert canonical_row is not None
        canonical_id = _as_uuid(canonical_row[0])
        canonical_version_id = _as_uuid(canonical_row[1])
        canonical_version = _as_int(canonical_row[2])

        rc_row = connection.execute(
            "select regulatory_concept_id from registry.regulatory_concepts "
            "where source_id = %s and external_code = %s and definition_version = 1",
            (source_id, concept.external_code),
        ).fetchone()
        if rc_row is None:
            rc_snapshot: dict[str, object] = {
                "source_code": config.source_code,
                "code": concept.external_code,
                "definition_version": 1,
                "label": concept.label,
                "reporting_scope_codes": [SCOPE_CODE],
                "lifecycle": "active",
                "valid_from": VALID_FROM.isoformat(),
            }
            rc_row = connection.execute(
                "insert into registry.regulatory_concepts ("
                "source_id, external_code, definition_version, label, definition, "
                "lifecycle, valid_from, valid_to, definition_snapshot, definition_hash, git_sha"
                ") values (%s, %s, 1, %s, %s, 'active', %s, null, %s::jsonb, %s, %s) "
                "returning regulatory_concept_id",
                (
                    source_id,
                    concept.external_code,
                    concept.label,
                    f"Synthetic concept for {concept.canonical_concept_code}.",
                    VALID_FROM,
                    canonical_json(rc_snapshot),
                    definition_hash(rc_snapshot),
                    git_sha,
                ),
            ).fetchone()
            assert rc_row is not None
            rc_id = _as_uuid(rc_row[0])
            connection.execute(
                "insert into registry.regulatory_concept_scopes "
                "(regulatory_concept_id, reporting_scope_id) values (%s, %s)",
                (rc_id, scope_id),
            )
        else:
            rc_id = _as_uuid(rc_row[0])

        map_row = connection.execute(
            "select concept_mapping_id from semantic.concept_mappings "
            "where regulatory_concept_id = %s and reporting_scope_id = %s "
            "and canonical_concept_id = %s",
            (rc_id, scope_id, canonical_id),
        ).fetchone()
        if map_row is None:
            map_row = connection.execute(
                "insert into semantic.concept_mappings ("
                "regulatory_concept_id, reporting_scope_id, canonical_concept_id"
                ") values (%s, %s, %s) returning concept_mapping_id",
                (rc_id, scope_id, canonical_id),
            ).fetchone()
            assert map_row is not None
        mapping_id = _as_uuid(map_row[0])

        mv_row = connection.execute(
            "select concept_mapping_version_id from semantic.concept_mapping_versions "
            "where concept_mapping_id = %s and definition_version = 1",
            (mapping_id,),
        ).fetchone()
        if mv_row is None:
            mv_snapshot: dict[str, object] = {
                "source_code": config.source_code,
                "regulatory_concept_code": concept.external_code,
                "canonical_concept_code": concept.canonical_concept_code,
                "canonical_concept_definition_version": canonical_version,
                "reporting_scope_code": SCOPE_CODE,
                "definition_version": 1,
                "comparability": "EXACT",
                "lifecycle": "active",
                "valid_from": VALID_FROM.isoformat(),
            }
            connection.execute(
                "insert into semantic.concept_mapping_versions ("
                "concept_mapping_id, canonical_concept_id, reporting_scope_id, "
                "canonical_concept_version_id, definition_version, valid_from, valid_to, "
                "transformation_key, comparability, lifecycle, methodology_notes, "
                "provenance, definition_snapshot, definition_hash, git_sha"
                ") values (%s, %s, %s, %s, 1, %s, null, null, 'EXACT', 'active', "
                "%s, %s, %s::jsonb, %s, %s)",
                (
                    mapping_id,
                    canonical_id,
                    scope_id,
                    canonical_version_id,
                    VALID_FROM,
                    "Direct synthetic test mapping with exact MXN amounts.",
                    "Synthetic readiness test fixture (ADR 0022).",
                    canonical_json(mv_snapshot),
                    definition_hash(mv_snapshot),
                    git_sha,
                ),
            )
        concept_by_code[concept.external_code] = (rc_id, concept.label)
    return concept_by_code


def _ensure_definitions(
    connection: DatabaseConnection,
    config: SyntheticConfig,
    git_sha: str,
) -> _Definitions:
    # Definitions tables are SELECT-only for service_role; write them as table owner,
    # matching publish_definitions, because publish_definitions hardcodes CNBV.
    with connection.transaction():
        connection.execute(
            "select pg_advisory_xact_lock(hashtextextended('mbm.definitions', 0))"
        )
        scope_row = connection.execute(
            "select reporting_scope_id from registry.reporting_scopes where scope_code = %s",
            (SCOPE_CODE,),
        ).fetchone()
        assert scope_row is not None
        scope_id = _as_uuid(scope_row[0])
        assert (
            connection.execute(
                "select 1 from registry.measurement_units where unit_code = %s",
                (UNIT_CODE,),
            ).fetchone()
            is not None
        )
        regulator_id, source_id = _ensure_regulator_and_source(connection, config, git_sha)
        registration_by_code, identity_hash = _ensure_institutions(
            connection, config, regulator_id, git_sha
        )
        concept_by_code = _ensure_concepts_and_mappings(
            connection, config, source_id, scope_id, git_sha
        )
    return _Definitions(
        regulator_id=regulator_id,
        source_id=source_id,
        scope_id=scope_id,
        identity_definition_hash=identity_hash,
        registration_by_code=registration_by_code,
        concept_by_code=concept_by_code,
    )


def _build_observed_release(
    csv_bytes: bytes,
    config: SyntheticConfig,
    observed_at: datetime,
) -> ObservedRelease:
    first_line = csv_bytes.split(b"\n", 1)[0]
    line_terminator = "crlf" if first_line.endswith(b"\r") else "lf"
    header_text = first_line.rstrip(b"\r").decode("utf-8")
    structure = CsvTextStructure(
        header_sha256=sha256(header_text.encode("utf-8")).hexdigest(),
        has_bom=False,
        line_terminator=line_terminator,
    )
    discovered = DiscoveredRelease(
        source_code=config.source_code,
        source_definition_version=1,
        release_family_key=config.release_family_key,
        identity_scheme=config.identity_scheme,
        artifacts=(
            DiscoveredArtifact(
                artifact_role=ARTIFACT_ROLE,
                artifact_format=SourceFormat.CSV,
                original_url=config.artifact_url,
            ),
        ),
    )
    http_obs = HttpObservation(
        requested_url=config.artifact_url,
        final_url=config.artifact_url,
        redirect_chain=(),
        status_code=200,
        content_type="text/csv",
        content_length=len(csv_bytes),
        content_encoding=None,
        etag=None,
        last_modified=None,
        content_disposition=None,
        observed_at=observed_at,
    )
    validated = ValidatedArtifact(
        artifact_role=ARTIFACT_ROLE,
        artifact_format=SourceFormat.CSV,
        filename=config.artifact_filename,
        catalog_mime_type="text/csv",
        sha256=sha256(csv_bytes).hexdigest(),
        byte_length=len(csv_bytes),
        content=csv_bytes,
        http=http_obs,
        structure=structure,
    )
    return ObservedRelease.from_validated_artifacts(discovered, (validated,))


def _load_prior_family(
    connection: DatabaseConnection,
    source_id: UUID,
    config: SyntheticConfig,
) -> tuple[PriorFamilyState, dict[str, UUID], dict[tuple[UUID, str], UUID]]:
    release_rows = connection.execute(
        "select r.source_release_id, r.release_identity_hash, sup.release_identity_hash "
        "from evidence.source_releases as r "
        "left join evidence.source_releases as sup "
        "on sup.source_release_id = r.supersedes_source_release_id "
        "where r.source_id = %s and r.release_family_key = %s",
        (source_id, config.release_family_key),
    ).fetchall()
    artifact_rows = connection.execute(
        "select a.source_release_id, a.source_artifact_id, a.artifact_role, a.sha256 "
        "from evidence.source_artifacts as a "
        "join evidence.source_releases as r using (source_release_id) "
        "where r.source_id = %s and r.release_family_key = %s "
        "order by a.source_release_id, a.artifact_role",
        (source_id, config.release_family_key),
    ).fetchall()

    pairs_by_release: dict[UUID, list[tuple[str, str]]] = {}
    artifact_by_release_role: dict[tuple[UUID, str], UUID] = {}
    for rid_raw, aid_raw, role_raw, digest_raw in artifact_rows:
        rid, aid = _as_uuid(rid_raw), _as_uuid(aid_raw)
        role, digest = _as_str(role_raw), _as_str(digest_raw)
        pairs_by_release.setdefault(rid, []).append((role, digest))
        artifact_by_release_role[(rid, role)] = aid

    release_id_by_identity: dict[str, UUID] = {}
    cataloged: list[CatalogedRelease] = []
    for rid_raw, identity_raw, sup_raw in release_rows:
        rid = _as_uuid(rid_raw)
        identity = _as_str(identity_raw)
        sup_identity = None if sup_raw is None else _as_str(sup_raw)
        release_id_by_identity[identity] = rid
        cataloged.append(
            CatalogedRelease(
                release_identity_hash=identity,
                supersedes_release_identity_hash=sup_identity,
                artifact_sha256_by_role=tuple(sorted(pairs_by_release.get(rid, ()))),
            )
        )
    prior = PriorFamilyState(
        source_code=config.source_code,
        release_family_key=config.release_family_key,
        releases=tuple(cataloged),
    )
    return prior, release_id_by_identity, artifact_by_release_role


def load_synthetic_regulator(
    connection: DatabaseConnection,
    store: ArtifactStore,
    *,
    csv_bytes: bytes | None = None,
    config: SyntheticConfig = DEFAULT_CONFIG,
    observed_at: datetime = SYNTH_OBSERVED_AT,
    git_sha: str = SYNTH_GIT_SHA,
) -> SyntheticLoadReport:
    """Persist synthetic definitions, evidence, facts, and accepted decisions obeying all rules."""
    if connection.info.transaction_status != pq.TransactionStatus.IDLE:
        raise RuntimeError("connection must not have an open transaction")
    raw_csv = build_synthetic_csv() if csv_bytes is None else csv_bytes
    parsed_rows = parse_synthetic_csv(raw_csv, filename=config.artifact_filename)
    observed_release = _build_observed_release(raw_csv, config, observed_at)
    artifact = observed_release.artifacts[0]

    payload = ArtifactPayload.from_bytes(raw_csv, mime_type="text/csv")
    stored = store.put_if_absent(payload).artifact
    store.verify(stored)

    defs = _ensure_definitions(connection, config, git_sha)

    # Runtime ingestion uses service_role and respects every trigger and column-level grant.
    with connection.transaction():
        connection.execute("set transaction isolation level read committed")
        connection.execute("set local role service_role")
        run_row = connection.execute(
            "insert into audit.ingestion_runs ("
            "source_id, source_definition_version, trigger_kind, parameters, "
            "parser_implementation_key, parser_implementation_version, "
            "identity_definition_hash, git_sha"
            ") values (%s, 1, 'test', '{}'::jsonb, %s, %s, %s, %s) "
            "returning ingestion_run_id",
            (
                defs.source_id,
                PARSER_KEY,
                PARSER_VERSION,
                defs.identity_definition_hash,
                git_sha,
            ),
        ).fetchone()
        assert run_row is not None
        run_id = _as_uuid(run_row[0])
        connection.execute(
            "update audit.ingestion_runs set status = 'running' where ingestion_run_id = %s",
            (run_id,),
        )

        prior, release_by_identity, artifact_by_release_role = _load_prior_family(
            connection, defs.source_id, config
        )
        classification = classify_release(observed_release, prior)
        if classification.change is ReleaseChange.UNCHANGED:
            source_release_id = release_by_identity[classification.release_identity_hash]
            source_artifact_id = artifact_by_release_role[(source_release_id, ARTIFACT_ROLE)]
        else:
            supersedes_id = (
                None
                if classification.supersedes_release_identity_hash is None
                else release_by_identity[classification.supersedes_release_identity_hash]
            )
            rel_row = connection.execute(
                "insert into evidence.source_releases ("
                "source_id, release_family_key, revision, covered_period_start, "
                "covered_period_end, published_at, first_observed_at, release_identity_hash, "
                "metadata, supersedes_source_release_id"
                ") values (%s, %s, null, null, null, null, %s, %s, %s::jsonb, %s) "
                "returning source_release_id",
                (
                    defs.source_id,
                    config.release_family_key,
                    observed_release.first_observed_at,
                    observed_release.release_identity_hash,
                    canonical_json(observed_release.metadata.to_json_object()),
                    supersedes_id,
                ),
            ).fetchone()
            assert rel_row is not None
            source_release_id = _as_uuid(rel_row[0])
            art_row = connection.execute(
                "insert into evidence.source_artifacts ("
                "source_release_id, filename, original_url, final_url, mime_type, byte_length, "
                "sha256, artifact_role, storage_backend, storage_bucket, storage_key, "
                "first_observed_at"
                ") values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "returning source_artifact_id",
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
            assert art_row is not None
            source_artifact_id = _as_uuid(art_row[0])

        connection.execute(
            "insert into audit.ingestion_run_artifacts ("
            "ingestion_run_id, source_artifact_id, observed_url, final_url, observed_at, "
            "http_status_code, http_etag, http_last_modified, http_content_length, "
            "result, error_code, error_summary"
            ") values (%s, %s, %s, %s, %s, %s, null, null, %s, %s, null, null)",
            (
                run_id,
                source_artifact_id,
                artifact.http.requested_url,
                artifact.http.final_url,
                artifact.http.observed_at,
                artifact.http.status_code,
                artifact.http.content_length,
                classification.artifacts[0].result.value,
            ),
        )

        facts_inserted = 0
        facts_unchanged = 0
        for row in parsed_rows:
            reg_id = defs.registration_by_code[row.institution_code]
            concept_id, concept_label = defs.concept_by_code[row.concept_code]
            existing = connection.execute(
                "select reported_fact_id, parsed_value from serving.current_observed_facts "
                "where source_id = %s and regulatory_registration_id = %s "
                "and regulatory_concept_id = %s and reporting_scope_id = %s "
                "and period_kind = 'instant' and period_start is null and period_end = %s "
                "and unit_code = %s and dimensions = '{}'::jsonb",
                (defs.source_id, reg_id, concept_id, defs.scope_id, row.period_end, UNIT_CODE),
            ).fetchall()
            assert len(existing) <= 1
            if existing and _as_decimal(existing[0][1]) == row.amount:
                facts_unchanged += 1
                continue

            predecessor_id = None if not existing else _as_int(existing[0][0])
            reason = None if predecessor_id is None else "SOURCE_REVISION"
            fact_row = connection.execute(
                "insert into reported.reported_facts ("
                "regulatory_registration_id, regulator_id, regulatory_concept_id, source_id, "
                "reporting_scope_id, source_artifact_id, source_release_id, ingestion_run_id, "
                "source_definition_version, parser_implementation_key, "
                "parser_implementation_version, identity_definition_hash, period_kind, "
                "period_start, period_end, unit_code, dimensions, raw_value, parsed_value, "
                "raw_label, locator_kind, source_locator, first_observed_at, "
                "predecessor_reported_fact_id, supersession_reason"
                ") values ("
                "%s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s, %s, 'instant', null, %s, %s, "
                "'{}'::jsonb, %s, %s, %s, 'csv', %s::jsonb, %s, %s, %s"
                ") returning reported_fact_id",
                (
                    reg_id,
                    defs.regulator_id,
                    concept_id,
                    defs.source_id,
                    defs.scope_id,
                    source_artifact_id,
                    source_release_id,
                    run_id,
                    PARSER_KEY,
                    PARSER_VERSION,
                    defs.identity_definition_hash,
                    row.period_end,
                    UNIT_CODE,
                    row.raw_value,
                    row.amount,
                    concept_label,
                    canonical_json(row.locator),
                    observed_at,
                    predecessor_id,
                    reason,
                ),
            ).fetchone()
            assert fact_row is not None
            fact_id = _as_int(fact_row[0])
            facts_inserted += 1

            if predecessor_id is None:
                connection.execute(
                    "insert into audit.review_decisions ("
                    "reported_fact_id, decision, decided_at, actor_kind, human_actor_key, "
                    "policy_implementation_key, policy_implementation_version, policy_git_sha, "
                    "reason, corrects_review_decision_id"
                    ") values ("
                    "%s, 'ACCEPT', pg_catalog.clock_timestamp(), 'SYSTEM_POLICY', null, "
                    "%s, %s, %s, %s, null"
                    ")",
                    (fact_id, POLICY_KEY, POLICY_VERSION, git_sha, POLICY_ACCEPT_REASON),
                )

        status = (
            "no_change"
            if classification.change is ReleaseChange.UNCHANGED and facts_inserted == 0
            else "succeeded"
        )
        connection.execute(
            "update audit.ingestion_runs set status = %s where ingestion_run_id = %s",
            (status, run_id),
        )

    return SyntheticLoadReport(
        regulator_id=defs.regulator_id,
        source_id=defs.source_id,
        source_release_id=source_release_id,
        source_artifact_id=source_artifact_id,
        ingestion_run_id=run_id,
        release_identity_hash=observed_release.release_identity_hash,
        status=status,
        facts_inserted=facts_inserted,
        facts_unchanged=facts_unchanged,
    )
