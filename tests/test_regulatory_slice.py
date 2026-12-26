"""Integration and unit tests for CNBV three-period regulatory slice persistence."""

from __future__ import annotations

import dataclasses
import io
import zipfile
from collections.abc import Callable, Iterable
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import first_reviewed_bundle
from psycopg import pq

from mx_bank_monitor.config.loader import load_config_bundle
from mx_bank_monitor.config.models import ConfigBundle, SourceDefinition, SourceFormat
from mx_bank_monitor.ingestion.artifacts import (
    ArtifactBackendError,
    ArtifactPayload,
    LocalArtifactStore,
    PutArtifactResult,
    StoredArtifact,
    StoredArtifactLocation,
)
from mx_bank_monitor.ingestion.cnbv_historical_series import SourceNumber, SourcePeriod
from mx_bank_monitor.ingestion.cnbv_portfolio import (
    HISTORICAL_MEMBER_NAME,
    ArtifactFailure,
    CnbvPortfolioAdapter,
    ObservationOutcome,
)
from mx_bank_monitor.ingestion.cnbv_three_period_slice import (
    ThreePeriodSlice,
    parse_three_period_slice,
)
from mx_bank_monitor.ingestion.discovery import HttpObservation, ObservedRelease
from mx_bank_monitor.ingestion.http import DownloadedArtifact
from mx_bank_monitor.ingestion.ytd import ytd_to_monthly
from mx_bank_monitor.persistence import regulatory_slice
from mx_bank_monitor.persistence.definitions import publish_definitions
from mx_bank_monitor.persistence.regulatory_slice import (
    POLICY_KEY,
    POLICY_VERSION,
    RegulatorySliceError,
    ingest_regulatory_slice,
    period_bounds,
    record_human_decision,
)

pytestmark = pytest.mark.usefixtures("first_reviewed_banks")

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "cnbv" / "pr20"
GIT_SHA = "a" * 40
OBSERVED_AT = datetime(2026, 10, 4, 18, 36, 20, tzinfo=UTC)


def _bundle_and_source() -> tuple[ConfigBundle, SourceDefinition]:
    bundle = first_reviewed_bundle(load_config_bundle(CONFIG_DIR))
    source = next(item for item in bundle.sources.sources if item.code == "cnbv_portfolio")
    return bundle, source


def _zip_csv(payload: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(HISTORICAL_MEMBER_NAME, payload)
    return buffer.getvalue()


def _rewrite_csv(payload: bytes, transform: Callable[[list[str]], list[str]]) -> bytes:
    text = payload.decode("utf-8")
    assert text.endswith("\r\n")
    lines = text[:-2].split("\r\n")
    updated = [lines[0], *transform(lines[1:])]
    return ("\r\n".join(updated) + "\r\n").encode("utf-8")


def _build_outcome(
    source: SourceDefinition,
    *,
    historical_csv: bytes | None = None,
    concept_csv: bytes | None = None,
    institution_csv: bytes | None = None,
    observed_at: datetime = OBSERVED_AT,
) -> ObservationOutcome:
    adapter = CnbvPortfolioAdapter(source)
    discovered = adapter.discover()
    contents = {
        "concept_catalog": (
            (FIXTURE_DIR / "cat_conceptos_40.fixture.csv").read_bytes()
            if concept_csv is None
            else concept_csv
        ),
        "institution_catalog": (
            (FIXTURE_DIR / "cat_instituciones_40.fixture.csv").read_bytes()
            if institution_csv is None
            else institution_csv
        ),
        "historical_series_data": (
            (FIXTURE_DIR / "sh_datos_40.fixture.zip").read_bytes()
            if historical_csv is None
            else _zip_csv(historical_csv)
        ),
    }
    validated = []
    for artifact in discovered.artifacts:
        content = contents[artifact.artifact_role]
        content_type = (
            "application/x-zip-compressed"
            if artifact.artifact_format is SourceFormat.ZIP
            else "application/octet-stream"
        )
        observation = HttpObservation(
            requested_url=artifact.original_url,
            final_url=artifact.original_url,
            redirect_chain=(),
            status_code=200,
            content_type=content_type,
            content_length=len(content),
            content_encoding=None,
            etag=None,
            last_modified=None,
            content_disposition=None,
            observed_at=observed_at,
        )
        downloaded = DownloadedArtifact(
            url=artifact.original_url,
            content=content,
            content_type=content_type,
            observation=observation,
        )
        validated.append(adapter.validate(artifact, downloaded))
    release = ObservedRelease.from_validated_artifacts(discovered, validated)
    return ObservationOutcome(release=release, failure=None)


def _publish(
    connection: psycopg.Connection[tuple[object, ...]],
    bundle: ConfigBundle,
) -> None:
    publish_definitions(connection, bundle, git_sha=GIT_SHA)
    if connection.info.transaction_status != pq.TransactionStatus.IDLE:
        connection.commit()


def _scalar(database_url: str, query: str, params: tuple[object, ...] = ()) -> object:
    with psycopg.connect(database_url, autocommit=True) as conn:
        row = conn.execute(query, params).fetchone()
        assert row is not None
        return row[0]


def _rows(
    database_url: str,
    query: str,
    params: tuple[object, ...] = (),
) -> list[tuple[object, ...]]:
    with psycopg.connect(database_url, autocommit=True) as conn:
        return conn.execute(query, params).fetchall()


def _replace_one_parsed_value(
    original_parse: Callable[[ObservedRelease], ThreePeriodSlice],
    *,
    target_entidad: str,
    target_concept: str,
    target_period: str,
    target_saldo: str,
    new_raw: str,
) -> Callable[[ObservedRelease], ThreePeriodSlice]:
    def fake_parse(release: ObservedRelease) -> ThreePeriodSlice:
        parsed = original_parse(release)
        new_rows = []
        replaced = False
        for row in parsed.rows:
            if (
                row.entidad == target_entidad
                and row.idconcepto == target_concept
                and row.periodo.raw == target_period
                and row.saldo == target_saldo
            ):
                new_rows.append(dataclasses.replace(row, valor=SourceNumber.parse(new_raw)))
                replaced = True
            else:
                new_rows.append(row)
        assert replaced
        return dataclasses.replace(parsed, rows=tuple(new_rows))

    return fake_parse


class _FailingStore:
    def put_if_absent(self, payload: ArtifactPayload, /) -> PutArtifactResult:
        raise ArtifactBackendError("Simulated storage outage.")

    def get(self, location: StoredArtifactLocation, /) -> bytes:
        raise ArtifactBackendError("Simulated storage outage.")

    def verify(self, artifact: StoredArtifact, /) -> None:
        raise ArtifactBackendError("Simulated storage outage.")


def test_period_bounds_handles_december_and_leap_february() -> None:
    assert period_bounds(SourcePeriod.parse("202612"), "instant") == (None, date(2026, 12, 31))
    assert period_bounds(SourcePeriod.parse("202612"), "duration") == (
        date(2026, 1, 1),
        date(2026, 12, 31),
    )
    assert period_bounds(SourcePeriod.parse("202402"), "instant") == (None, date(2024, 2, 29))
    assert period_bounds(SourcePeriod.parse("202402"), "duration") == (
        date(2024, 1, 1),
        date(2024, 2, 29),
    )
    assert period_bounds(SourcePeriod.parse("202602"), "instant") == (None, date(2026, 2, 28))
    assert period_bounds(SourcePeriod.parse("200002"), "instant") == (None, date(2000, 2, 29))
    assert period_bounds(SourcePeriod.parse("202604"), "instant") == (None, date(2026, 4, 30))
    assert period_bounds(SourcePeriod.parse("202601"), "duration") == (
        date(2026, 1, 1),
        date(2026, 1, 31),
    )
    with pytest.raises(ValueError, match="period_kind"):
        period_bounds(SourcePeriod.parse("202606"), "unknown")


def test_first_run_persists_facts_lineage_canonical_observations_and_ytd_monthly(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(source)
    assert outcome.release is not None
    expected_slice = parse_three_period_slice(outcome.release)
    store = LocalArtifactStore(tmp_path)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        report = ingest_regulatory_slice(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
        )

    assert report.status == "succeeded"
    assert report.release_identity_hash == outcome.release.release_identity_hash
    assert report.facts_inserted == 72
    assert report.facts_accepted == 72
    assert report.facts_pending == 0
    assert report.facts_unchanged == 0

    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 72
    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == 72
    decision_meta = _rows(
        migrated_database_url,
        """
        select distinct
            decision,
            actor_kind,
            policy_implementation_key,
            policy_implementation_version,
            policy_git_sha
        from audit.review_decisions
        """,
    )
    assert decision_meta == [("ACCEPT", "SYSTEM_POLICY", POLICY_KEY, POLICY_VERSION, GIT_SHA)]

    lineage_count = _scalar(
        migrated_database_url,
        """
        select count(*)
        from reported.reported_facts as f
        join evidence.source_artifacts as a
          on a.source_artifact_id = f.source_artifact_id
        join evidence.source_releases as r
          on r.source_release_id = a.source_release_id
        join audit.ingestion_runs as run
          on run.ingestion_run_id = f.ingestion_run_id
        where run.ingestion_run_id = %s
          and r.release_identity_hash = %s
          and a.artifact_role = 'historical_series_data'
          and run.status = 'succeeded'
          and run.artifacts_observed_count = 3
          and run.artifacts_new_count = 3
        """,
        (report.ingestion_run_id, outcome.release.release_identity_hash),
    )
    assert lineage_count == 72

    period_shapes = _rows(
        migrated_database_url,
        """
        select distinct rc.external_code, f.period_kind, f.period_start
        from reported.reported_facts as f
        join registry.regulatory_concepts as rc
          on rc.regulatory_concept_id = f.regulatory_concept_id
        order by rc.external_code
        """,
    )
    assert period_shapes == [
        ("40100013", "duration", date(2026, 1, 1)),
        ("40100085", "instant", None),
        ("40100185", "instant", None),
    ]

    canonical_rows = _rows(
        migrated_database_url,
        """
        select
            reg.registration_code,
            rc.external_code,
            co.period_end,
            co.canonical_value
        from semantic.canonical_observations_v1 as co
        join registry.regulatory_registrations as reg
          on reg.regulatory_registration_id = co.regulatory_registration_id
        join registry.regulatory_concepts as rc
          on rc.regulatory_concept_id = co.regulatory_concept_id
        """,
    )
    assert len(canonical_rows) == 36
    canonical_map = {
        (str(reg_code), str(concept_code), period_end): value
        for reg_code, concept_code, period_end, value in canonical_rows
    }
    expected_canonical = {
        (
            row.entidad,
            row.idconcepto,
            period_bounds(row.periodo, "duration" if row.idconcepto == "40100013" else "instant")[
                1
            ],
        ): row.valor.value
        for row in expected_slice.rows
        if row.saldo == "130" and row.valor is not None
    }
    assert canonical_map == expected_canonical

    bbva_ytd_rows = _rows(
        migrated_database_url,
        """
        select co.period_end, co.canonical_value
        from semantic.canonical_observations_v1 as co
        join registry.institutions as inst
          on inst.institution_id = co.institution_id
        where inst.institution_code = 'bbva_mexico'
          and co.concept_code = 'net_income_ytd'
        order by co.period_end
        """,
    )
    assert [row[0] for row in bbva_ytd_rows] == [
        date(2026, 4, 30),
        date(2026, 5, 31),
        date(2026, 6, 30),
    ]
    ytd_values = [row[1] for row in bbva_ytd_rows]
    assert all(isinstance(item, Decimal) for item in ytd_values)
    monthly = ytd_to_monthly([item for item in ytd_values if isinstance(item, Decimal)])
    assert monthly == [
        Decimal("31845265985.56"),
        Decimal("40240189847.31") - Decimal("31845265985.56"),
        Decimal("48226757648.51") - Decimal("40240189847.31"),
    ]


def test_rerun_is_no_change_and_leaves_evidence_and_facts_unchanged(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(source)
    store = LocalArtifactStore(tmp_path)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        first = ingest_regulatory_slice(connection, outcome, store, source=source, git_sha=GIT_SHA)
        assert first.status == "succeeded"

        counts_before = {
            table: _scalar(migrated_database_url, f"select count(*) from {table}")
            for table in (
                "evidence.source_releases",
                "evidence.source_artifacts",
                "reported.reported_facts",
                "audit.review_decisions",
                "audit.ingestion_runs",
                "audit.ingestion_run_artifacts",
            )
        }

        second = ingest_regulatory_slice(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
        )

    assert second.status == "no_change"
    assert second.facts_inserted == 0
    assert second.facts_accepted == 0
    assert second.facts_pending == 0
    assert second.facts_unchanged == 72

    for table in (
        "evidence.source_releases",
        "evidence.source_artifacts",
        "reported.reported_facts",
        "audit.review_decisions",
    ):
        assert _scalar(migrated_database_url, f"select count(*) from {table}") == counts_before[
            table
        ]
    assert _scalar(migrated_database_url, "select count(*) from audit.ingestion_runs") == 2
    assert (
        _scalar(migrated_database_url, "select count(*) from audit.ingestion_run_artifacts") == 6
    )
    second_obs = _rows(
        migrated_database_url,
        """
        select result
        from audit.ingestion_run_artifacts
        where ingestion_run_id = %s
        """,
        (second.ingestion_run_id,),
    )
    assert second_obs == [("reused",), ("reused",), ("reused",)]


def test_revised_value_in_new_zip_requires_human_accept_before_publishing(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    base_csv = (FIXTURE_DIR / "sh_datos_40.fixture.csv").read_bytes()
    old_line = '40,40100185,"040012","202606",130,2196534521928.73'
    new_line = '40,40100185,"040012","202606",130,2196534521999.99'
    revised_csv = _rewrite_csv(
        base_csv,
        lambda lines: [new_line if line == old_line else line for line in lines],
    )
    assert revised_csv != base_csv

    first_outcome = _build_outcome(source)
    second_outcome = _build_outcome(
        source,
        historical_csv=revised_csv,
        observed_at=OBSERVED_AT + timedelta(days=1),
    )

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(connection, first_outcome, store, source=source, git_sha=GIT_SHA)
        second = ingest_regulatory_slice(
            connection,
            second_outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
        )

        assert second.status == "succeeded"
        assert second.facts_inserted == 1
        assert second.facts_accepted == 0
        assert second.facts_pending == 1
        assert second.facts_unchanged == 71

        successor_rows = _rows(
            migrated_database_url,
            """
            select
                reported_fact_id,
                predecessor_reported_fact_id,
                supersession_reason,
                parsed_value
            from reported.reported_facts
            where ingestion_run_id = %s
            """,
            (second.ingestion_run_id,),
        )
        assert len(successor_rows) == 1
        new_fact_id, predecessor_id, reason, parsed_value = successor_rows[0]
        assert isinstance(new_fact_id, int)
        assert isinstance(predecessor_id, int)
        assert reason == "SOURCE_REVISION"
        assert parsed_value == Decimal("2196534521999.99")

        publishable_before = _scalar(
            migrated_database_url,
            """
            select cpf.parsed_value
            from serving.current_publishable_facts as cpf
            join registry.regulatory_registrations as reg
              on reg.regulatory_registration_id = cpf.regulatory_registration_id
            join registry.regulatory_concepts as rc
              on rc.regulatory_concept_id = cpf.regulatory_concept_id
            join registry.reporting_scopes as rs
              on rs.reporting_scope_id = cpf.reporting_scope_id
            where reg.registration_code = '040012'
              and rc.external_code = '40100185'
              and rs.scope_code = 'individual_legal_entity'
              and cpf.period_end = date '2026-06-30'
            """,
        )
        assert publishable_before == Decimal("2196534521928.73")

        decision_id = record_human_decision(
            connection,
            reported_fact_id=new_fact_id,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Verified revised CNBV loan balance.",
            expected_head_decision_id=None,
        )
        assert isinstance(decision_id, int)

    publishable_after = _scalar(
        migrated_database_url,
        """
        select cpf.parsed_value
        from serving.current_publishable_facts as cpf
        join registry.regulatory_registrations as reg
          on reg.regulatory_registration_id = cpf.regulatory_registration_id
        join registry.regulatory_concepts as rc
          on rc.regulatory_concept_id = cpf.regulatory_concept_id
        join registry.reporting_scopes as rs
          on rs.reporting_scope_id = cpf.reporting_scope_id
        where reg.registration_code = '040012'
          and rc.external_code = '40100185'
          and rs.scope_code = 'individual_legal_entity'
          and cpf.period_end = date '2026-06-30'
        """,
    )
    assert publishable_after == Decimal("2196534521999.99")


def test_unchanged_values_in_new_zip_succeeds_with_zero_new_facts(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    base_csv = (FIXTURE_DIR / "sh_datos_40.fixture.csv").read_bytes()
    old_distractor = '40,40100001,"040002","200012",130,404155539381.0'
    new_distractor = '40,40100001,"040002","200012",130,404155539382.0'
    revised_csv = _rewrite_csv(
        base_csv,
        lambda lines: [new_distractor if line == old_distractor else line for line in lines],
    )
    assert revised_csv != base_csv

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection,
            _build_outcome(source),
            store,
            source=source,
            git_sha=GIT_SHA,
        )
        second = ingest_regulatory_slice(
            connection,
            _build_outcome(
                source,
                historical_csv=revised_csv,
                observed_at=OBSERVED_AT + timedelta(days=1),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
        )

    assert second.status == "succeeded"
    assert second.facts_inserted == 0
    assert second.facts_accepted == 0
    assert second.facts_pending == 0
    assert second.facts_unchanged == 72
    assert _scalar(migrated_database_url, "select count(*) from evidence.source_releases") == 2
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 72


def test_parser_version_bump_with_same_values_inserts_zero_facts(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(source)
    store = LocalArtifactStore(tmp_path)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(connection, outcome, store, source=source, git_sha=GIT_SHA)
        monkeypatch.setattr(regulatory_slice, "PARSER_VERSION", "2")
        second = ingest_regulatory_slice(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
        )

    assert second.status == "no_change"
    assert second.facts_inserted == 0
    assert second.facts_unchanged == 72
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 72


def test_parser_version_bump_with_changed_parse_creates_pending_extraction_correction(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(source)
    store = LocalArtifactStore(tmp_path)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(connection, outcome, store, source=source, git_sha=GIT_SHA)
        monkeypatch.setattr(regulatory_slice, "PARSER_VERSION", "2")
        monkeypatch.setattr(
            regulatory_slice,
            "parse_three_period_slice",
            _replace_one_parsed_value(
                parse_three_period_slice,
                target_entidad="040012",
                target_concept="40100185",
                target_period="202606",
                target_saldo="130",
                new_raw="2196534521000.0",
            ),
        )
        second = ingest_regulatory_slice(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
        )

    assert second.status == "succeeded"
    assert second.facts_inserted == 1
    assert second.facts_accepted == 0
    assert second.facts_pending == 1
    assert second.facts_unchanged == 71

    correction = _rows(
        migrated_database_url,
        """
        select
            f.supersession_reason,
            f.parser_implementation_version,
            f.source_artifact_id = pred.source_artifact_id,
            exists (
                select 1
                from audit.review_decisions as rd
                where rd.reported_fact_id = f.reported_fact_id
            )
        from reported.reported_facts as f
        join reported.reported_facts as pred
          on pred.reported_fact_id = f.predecessor_reported_fact_id
        where f.ingestion_run_id = %s
        """,
        (second.ingestion_run_id,),
    )
    assert correction == [("EXTRACTION_CORRECTION", "2", True, False)]


def test_determinism_violation_fails_run_and_inserts_nothing(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(source)
    store = LocalArtifactStore(tmp_path)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(connection, outcome, store, source=source, git_sha=GIT_SHA)
        monkeypatch.setattr(
            regulatory_slice,
            "parse_three_period_slice",
            _replace_one_parsed_value(
                parse_three_period_slice,
                target_entidad="040012",
                target_concept="40100185",
                target_period="202606",
                target_saldo="130",
                new_raw="2196534521000.0",
            ),
        )
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(connection, outcome, store, source=source, git_sha=GIT_SHA)

    assert raised.value.code == "determinism_violation"
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 72
    latest_run = _rows(
        migrated_database_url,
        """
        select status, error_code
        from audit.ingestion_runs
        order by created_at desc
        limit 1
        """,
    )
    assert latest_run == [("failed", "determinism_violation")]


@pytest.mark.parametrize("catalog_kind", ["concept", "institution"])
def test_label_mismatch_fails_run_with_zero_facts_and_keeps_evidence(
    migrated_database_url: str,
    tmp_path: Path,
    catalog_kind: str,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)

    if catalog_kind == "concept":
        concept_bytes = (FIXTURE_DIR / "cat_conceptos_40.fixture.csv").read_bytes()
        altered = concept_bytes.replace(b'"Resultado neto"', b'"Resultado neto alterado"')
        assert altered != concept_bytes
        outcome = _build_outcome(source, concept_csv=altered)
    else:
        inst_bytes = (FIXTURE_DIR / "cat_instituciones_40.fixture.csv").read_bytes()
        altered = inst_bytes.replace(b'"Banorte"', b'"Banorte alterado"')
        assert altered != inst_bytes
        outcome = _build_outcome(source, institution_csv=altered)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(connection, outcome, store, source=source, git_sha=GIT_SHA)

    assert raised.value.code == "label_mismatch"
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 0
    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == 0
    assert _scalar(migrated_database_url, "select count(*) from evidence.source_releases") == 1
    assert _scalar(migrated_database_url, "select count(*) from evidence.source_artifacts") == 3
    assert (
        _scalar(migrated_database_url, "select count(*) from audit.ingestion_run_artifacts") == 3
    )
    run_state = _rows(
        migrated_database_url,
        "select status, error_code from audit.ingestion_runs",
    )
    assert run_state == [("failed", "label_mismatch")]


def test_no_later_month_stores_all_facts_pending(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    base_csv = (FIXTURE_DIR / "sh_datos_40.fixture.csv").read_bytes()
    trimmed_csv = _rewrite_csv(
        base_csv,
        lambda lines: [line for line in lines if ',"202607",' not in line],
    )
    assert trimmed_csv != base_csv
    outcome = _build_outcome(source, historical_csv=trimmed_csv)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        report = ingest_regulatory_slice(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
        )

    assert report.status == "succeeded"
    assert report.facts_inserted == 72
    assert report.facts_accepted == 0
    assert report.facts_pending == 72
    assert report.facts_unchanged == 0
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 72
    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == 0
    assert (
        _scalar(migrated_database_url, "select count(*) from serving.current_publishable_facts")
        == 0
    )


def test_observation_failure_is_recorded(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    failed_url = (
        "https://portafolioinfdoctos.cnbv.gob.mx/Documentacion/minfo/"
        "CSV/series_historicas/BM/sh_datos_csv_40.zip"
    )
    outcome = ObservationOutcome(
        release=None,
        failure=ArtifactFailure(
            artifact_role="historical_series_data",
            observed_url=failed_url,
            error_code="artifact_not_found",
            error_summary="The artifact URL returned HTTP 404.",
            observed_at=OBSERVED_AT,
            final_url=failed_url,
            http_status_code=404,
        ),
    )

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(connection, outcome, store, source=source, git_sha=GIT_SHA)

    assert raised.value.code == "observation_failed"
    run_row = _rows(
        migrated_database_url,
        """
        select status, error_code, artifacts_observed_count, artifacts_failed_count
        from audit.ingestion_runs
        """,
    )
    assert run_row == [("failed", "artifact_not_found", 1, 1)]
    obs_row = _rows(
        migrated_database_url,
        """
        select result, error_code, http_status_code
        from audit.ingestion_run_artifacts
        """,
    )
    assert obs_row == [("failed", "artifact_not_found", 404)]


def test_storage_failure_is_recorded(
    migrated_database_url: str,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(source)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(
                connection,
                outcome,
                _FailingStore(),
                source=source,
                git_sha=GIT_SHA,
            )

    assert raised.value.code == "storage_failed"
    assert _rows(
        migrated_database_url,
        "select status, error_code from audit.ingestion_runs",
    ) == [("failed", "storage_failed")]
    assert _scalar(migrated_database_url, "select count(*) from evidence.source_releases") == 0
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 0


def test_missing_definitions_raises_without_creating_run(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    _, source = _bundle_and_source()
    outcome = _build_outcome(source)
    store = LocalArtifactStore(tmp_path)

    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(RegulatorySliceError) as raised,
    ):
        ingest_regulatory_slice(connection, outcome, store, source=source, git_sha=GIT_SHA)

    assert raised.value.code == "definitions_missing"
    assert _scalar(migrated_database_url, "select count(*) from audit.ingestion_runs") == 0


def test_record_human_decision_rejects_repeated_wrong_head_and_unknown_fact(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    base_csv = (FIXTURE_DIR / "sh_datos_40.fixture.csv").read_bytes()
    trimmed_csv = _rewrite_csv(
        base_csv,
        lambda lines: [line for line in lines if ',"202607",' not in line],
    )
    outcome = _build_outcome(source, historical_csv=trimmed_csv)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(connection, outcome, store, source=source, git_sha=GIT_SHA)

        fact_id = _scalar(
            migrated_database_url,
            """
            select reported_fact_id
            from reported.reported_facts
            order by reported_fact_id
            limit 1
            """,
        )
        assert isinstance(fact_id, int)

        first_decision_id = record_human_decision(
            connection,
            reported_fact_id=fact_id,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Initial review acceptance.",
            expected_head_decision_id=None,
        )

        with pytest.raises(RegulatorySliceError) as repeated:
            record_human_decision(
                connection,
                reported_fact_id=fact_id,
                decision="ACCEPT",
                actor_key="analyst_one",
                reason="Duplicate acceptance attempt.",
                expected_head_decision_id=first_decision_id,
            )
        assert repeated.value.code == "review_conflict"

        with pytest.raises(RegulatorySliceError) as wrong_head:
            record_human_decision(
                connection,
                reported_fact_id=fact_id,
                decision="REVOKE",
                actor_key="analyst_one",
                reason="Stale head revocation attempt.",
                expected_head_decision_id=None,
            )
        assert wrong_head.value.code == "review_conflict"

        with pytest.raises(RegulatorySliceError) as unknown_fact:
            record_human_decision(
                connection,
                reported_fact_id=999_999,
                decision="ACCEPT",
                actor_key="analyst_one",
                reason="Unknown fact attempt.",
                expected_head_decision_id=None,
            )
        assert unknown_fact.value.code == "review_conflict"

    assert (
        _scalar(
            migrated_database_url,
            "select count(*) from audit.review_decisions where reported_fact_id = %s",
            (fact_id,),
        )
        == 1
    )


def _newer_snapshot(source: SourceDefinition) -> ObservationOutcome:
    """A later snapshot whose only change is one row outside the reviewed slice."""

    def change_untargeted(rows: list[str]) -> list[str]:
        assert sum("404155539381.0" in row for row in rows) == 1
        return [row.replace("404155539381.0", "404155539382.0") for row in rows]

    payload = (FIXTURE_DIR / "sh_datos_40.fixture.csv").read_bytes()
    return _build_outcome(
        source,
        historical_csv=_rewrite_csv(payload, change_untargeted),
        observed_at=OBSERVED_AT + timedelta(days=30),
    )


def test_snapshot_superseded_while_parsing_creates_no_facts(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)

    def parse_while_another_run_finishes(release: ObservedRelease) -> ThreePeriodSlice:
        monkeypatch.setattr(regulatory_slice, "parse_three_period_slice", parse_three_period_slice)
        with psycopg.connect(migrated_database_url) as other:
            ingest_regulatory_slice(
                other, _newer_snapshot(source), store, source=source, git_sha=GIT_SHA
            )
        return parse_three_period_slice(release)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        monkeypatch.setattr(
            regulatory_slice, "parse_three_period_slice", parse_while_another_run_finishes
        )
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(
                connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
            )

    assert raised.value.code == "release_superseded"
    assert _rows(
        migrated_database_url,
        "select status, error_code from audit.ingestion_runs order by created_at",
    ) == [("failed", "release_superseded"), ("succeeded", None)]
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 72


def test_fact_and_decision_are_committed_together_or_not_at_all(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    with psycopg.connect(migrated_database_url, autocommit=True) as admin:
        admin.execute("revoke insert (decision) on audit.review_decisions from service_role")

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(
                connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
            )
    assert raised.value.code == "database_failed"
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 0
    assert _scalar(migrated_database_url, "select count(*) from evidence.source_artifacts") == 3

    with psycopg.connect(migrated_database_url, autocommit=True) as admin:
        admin.execute("grant insert (decision) on audit.review_decisions to service_role")
    with psycopg.connect(migrated_database_url) as connection:
        report = ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
    assert (report.status, report.facts_inserted, report.facts_accepted) == ("succeeded", 72, 72)


def test_saldo_decides_the_scope_and_only_the_bank_scope_is_canonical(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection,
            _build_outcome(source),
            LocalArtifactStore(tmp_path),
            source=source,
            git_sha=GIT_SHA,
        )

    assert _rows(
        migrated_database_url,
        "select f.source_locator -> 'row' ->> 'saldo', s.scope_code, count(*) "
        "from reported.reported_facts f join registry.reporting_scopes s "
        "using (reporting_scope_id) group by 1, 2 order by 1",
    ) == [("130", "individual_legal_entity", 36), ("133", "bank_with_sofom_er", 36)]
    assert _rows(
        migrated_database_url,
        "select s.scope_code, count(*) from semantic.canonical_observations_v1 o "
        "join registry.reporting_scopes s using (reporting_scope_id) group by 1",
    ) == [("individual_legal_entity", 36)]
    assert _rows(
        migrated_database_url, "select distinct dimensions from reported.reported_facts"
    ) == [({},)]


def test_source_definition_ahead_of_the_published_one_creates_no_run(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    ahead = source.model_copy(update={"definition_version": source.definition_version + 1})
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(
                connection,
                _build_outcome(ahead),
                LocalArtifactStore(tmp_path),
                source=ahead,
                git_sha=GIT_SHA,
            )

    assert raised.value.code == "definitions_missing"
    assert _scalar(migrated_database_url, "select count(*) from audit.ingestion_runs") == 0


_COPY_FACT = """
insert into reported.reported_facts (
    regulatory_registration_id, regulator_id, regulatory_concept_id, source_id,
    reporting_scope_id, source_artifact_id, source_release_id, ingestion_run_id,
    source_definition_version, parser_implementation_key, parser_implementation_version,
    identity_definition_hash, period_kind, period_start, period_end, unit_code, dimensions,
    raw_value, parsed_value, raw_label, locator_kind, source_locator, first_observed_at
)
select
    {registration}, regulator_id, regulatory_concept_id, source_id,
    reporting_scope_id, source_artifact_id, source_release_id, ingestion_run_id,
    source_definition_version, parser_implementation_key, parser_implementation_version,
    identity_definition_hash, period_kind, period_start, period_end, unit_code, dimensions,
    raw_value, parsed_value, raw_label, locator_kind, {locator}, first_observed_at
from reported.reported_facts as fact order by reported_fact_id limit 1
"""


@pytest.mark.parametrize(
    ("registration", "locator", "code"),
    [
        (
            "fact.regulatory_registration_id",
            "jsonb_set(fact.source_locator, '{line}', '1')",
            "lineage_ambiguous",
        ),
        (
            "(select r.regulatory_registration_id from registry.regulatory_registrations r "
            "where r.regulatory_registration_id <> fact.regulatory_registration_id limit 1)",
            "fact.source_locator",
            "identity_conflict",
        ),
    ],
)
def test_ambiguous_stored_facts_stop_the_run(
    migrated_database_url: str,
    tmp_path: Path,
    registration: str,
    locator: str,
    code: str,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    statement = _COPY_FACT.replace("{registration}", registration).replace("{locator}", locator)
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
        with connection.transaction():
            connection.execute(statement.encode())
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(
                connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
            )

    assert raised.value.code == code
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 73


def _edited_bundle(edit: Callable[[dict[str, Any]], None]) -> ConfigBundle:
    bundle, _ = _bundle_and_source()
    documents = deepcopy(bundle.model_dump(exclude_unset=True))
    edit(documents)
    return ConfigBundle.model_validate(documents)


def _item(items: Iterable[dict[str, Any]], code: str) -> dict[str, Any]:
    return next(item for item in items if item["code"] == code)


def test_inactive_institution_creates_no_run(migrated_database_url: str, tmp_path: Path) -> None:
    def edit(documents: dict[str, Any]) -> None:
        _item(documents["institutions"]["institutions"], "banorte")["lifecycle"] = "review_required"

    _, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, _edited_bundle(edit))
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(
                connection,
                _build_outcome(source),
                LocalArtifactStore(tmp_path),
                source=source,
                git_sha=GIT_SHA,
            )
    assert raised.value.code == "registration_unresolved"
    assert _scalar(migrated_database_url, "select count(*) from audit.ingestion_runs") == 0


def test_edited_source_without_a_new_version_creates_no_run(
    migrated_database_url: str, tmp_path: Path
) -> None:
    bundle, source = _bundle_and_source()
    edited = source.model_copy(update={"label": "Edited without a new version"})
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(
                connection,
                _build_outcome(source),
                LocalArtifactStore(tmp_path),
                source=edited,
                git_sha=GIT_SHA,
            )
    assert raised.value.code == "definitions_missing"


def test_new_concept_version_does_not_create_accepted_duplicates(
    migrated_database_url: str, tmp_path: Path
) -> None:
    def edit(documents: dict[str, Any]) -> None:
        mappings = documents["mappings"]
        concept = deepcopy(_item(mappings["regulatory_concepts"], "40100185"))
        concept["definition_version"] = 2
        mappings["regulatory_concepts"] = [*mappings["regulatory_concepts"], concept]

    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
        _publish(connection, _edited_bundle(edit))
        with pytest.raises(RegulatorySliceError, match="earlier concept version"):
            ingest_regulatory_slice(
                connection, _newer_snapshot(source), store, source=source, git_sha=GIT_SHA
            )
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 72


def test_definitions_published_while_parsing_stop_the_run(
    migrated_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def edit(documents: dict[str, Any]) -> None:
        institution = _item(documents["institutions"]["institutions"], "banorte")
        institution["definition_version"] = 2
        institution["canonical_label"] = "Banorte renamed"

    def parse_while_publishing(release: ObservedRelease) -> ThreePeriodSlice:
        with psycopg.connect(migrated_database_url) as other:
            _publish(other, _edited_bundle(edit))
        return parse_three_period_slice(release)

    bundle, source = _bundle_and_source()
    monkeypatch.setattr(regulatory_slice, "parse_three_period_slice", parse_while_publishing)
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(
                connection,
                _build_outcome(source),
                LocalArtifactStore(tmp_path),
                source=source,
                git_sha=GIT_SHA,
            )
    assert raised.value.code == "definitions_changed"
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 0


@pytest.mark.parametrize("cause", ["dropped_connection", "interrupt"])
def test_run_is_closed_when_it_dies_while_parsing(
    migrated_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    bundle, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        backend = connection.info.backend_pid

        def die(release: ObservedRelease) -> ThreePeriodSlice:
            if cause == "interrupt":
                raise KeyboardInterrupt
            with psycopg.connect(migrated_database_url, autocommit=True) as admin:
                admin.execute("select pg_terminate_backend(%s, 5000)", (backend,))
            return parse_three_period_slice(release)

        monkeypatch.setattr(regulatory_slice, "parse_three_period_slice", die)
        expected = KeyboardInterrupt if cause == "interrupt" else RegulatorySliceError
        with pytest.raises(expected):
            ingest_regulatory_slice(
                connection,
                _build_outcome(source),
                LocalArtifactStore(tmp_path),
                source=source,
                git_sha=GIT_SHA,
            )
    code = "interrupted" if cause == "interrupt" else "database_failed"
    assert _rows(
        migrated_database_url, "select status, error_code from audit.ingestion_runs"
    ) == [("failed", code)]


@pytest.mark.parametrize(
    ("parser_version", "code"), [("1", "determinism_violation"), ("2", "lineage_ambiguous")]
)
def test_recataloged_identical_zip_is_not_a_source_revision(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parser_version: str,
    code: str,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    catalog = (FIXTURE_DIR / "cat_conceptos_40.fixture.csv").read_bytes()
    changed_catalog = catalog.replace(b'"ROA",1,1,581', b'"ROA",1,1,582')
    assert changed_catalog != catalog
    second = _build_outcome(source, concept_csv=changed_catalog)
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
        monkeypatch.setattr(regulatory_slice, "PARSER_VERSION", parser_version)
        monkeypatch.setattr(
            regulatory_slice,
            "parse_three_period_slice",
            _replace_one_parsed_value(
                parse_three_period_slice,
                target_entidad="040012",
                target_concept="40100185",
                target_period="202606",
                target_saldo="130",
                new_raw="1.0",
            ),
        )
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(connection, second, store, source=source, git_sha=GIT_SHA)
    assert raised.value.code == code
    assert _scalar(migrated_database_url, "select count(*) from evidence.source_releases") == 2
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 72


def test_human_review_sequence_and_revoke_rule(migrated_database_url: str, tmp_path: Path) -> None:
    bundle, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection,
            _build_outcome(source),
            LocalArtifactStore(tmp_path),
            source=source,
            git_sha=GIT_SHA,
        )
        fact_id, head = _rows(
            migrated_database_url,
            "select reported_fact_id, review_decision_id from audit.review_decisions "
            "order by review_decision_id limit 1",
        )[0]
        assert isinstance(fact_id, int)
        assert isinstance(head, int)

        def decide(decision: str, expected: int) -> int:
            return record_human_decision(
                connection,
                reported_fact_id=fact_id,
                decision=decision,
                actor_key="analyst_one",
                reason="Checked against the source.",
                expected_head_decision_id=expected,
            )

        publishable = "select count(*) from serving.current_publishable_facts"
        revoked = decide("REVOKE", head)
        assert _scalar(migrated_database_url, publishable) == 71
        rejected = decide("REJECT", revoked)
        with pytest.raises(RegulatorySliceError, match="REVOKE requires"):
            decide("REVOKE", rejected)
        decide("ACCEPT", rejected)
        assert _scalar(migrated_database_url, publishable) == 72

        connection.execute("select 1")
        with pytest.raises(RegulatorySliceError, match="open transaction"):
            decide("REVOKE", rejected)


def test_draft_mapping_cannot_decide_the_period(migrated_database_url: str, tmp_path: Path) -> None:
    def edit(documents: dict[str, Any]) -> None:
        for mapping in documents["mappings"]["mappings"]:
            if mapping["regulatory_concept_code"] == "40100013":
                mapping["lifecycle"] = "draft"

    _, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, _edited_bundle(edit))
        with pytest.raises(RegulatorySliceError, match="active mappings"):
            ingest_regulatory_slice(
                connection,
                _build_outcome(source),
                LocalArtifactStore(tmp_path),
                source=source,
                git_sha=GIT_SHA,
            )
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 0


def test_oversized_failure_metadata_keeps_the_original_cause(
    migrated_database_url: str, tmp_path: Path
) -> None:
    bundle, source = _bundle_and_source()
    failure = ArtifactFailure(
        artifact_role="historical_series_data",
        observed_url="https://portafolioinfdoctos.cnbv.gob.mx/missing.zip",
        error_code="artifact_not_found",
        error_summary="The artifact URL returned HTTP 404.",
        observed_at=OBSERVED_AT,
        http_status_code=404,
        http_etag="x" * 5000,
    )
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(
                connection,
                ObservationOutcome(release=None, failure=failure),
                LocalArtifactStore(tmp_path),
                source=source,
                git_sha=GIT_SHA,
            )
    assert raised.value.code == "observation_failed"
    assert _rows(
        migrated_database_url, "select status, error_code from audit.ingestion_runs"
    ) == [("failed", "artifact_not_found")]
