"""Offline integration tests for the real-derived PR20 parser fixture."""

from __future__ import annotations

import hashlib
import json
import zlib
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from mx_bank_monitor.config.loader import load_config_bundle
from mx_bank_monitor.config.models import SourceFormat
from mx_bank_monitor.ingestion.cnbv_portfolio import (
    CONCEPT_CATALOG_HEADER,
    HISTORICAL_SERIES_HEADER,
    INSTITUTION_CATALOG_HEADER,
    CnbvPortfolioAdapter,
)
from mx_bank_monitor.ingestion.cnbv_three_period_slice import (
    REQUIRED_SALDO_CODES,
    THREE_PERIOD_SELECTION,
    parse_three_period_slice,
)
from mx_bank_monitor.ingestion.discovery import HttpObservation, ObservedRelease
from mx_bank_monitor.ingestion.http import DownloadedArtifact

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "cnbv" / "pr20"
SOURCE_RELEASE = "d9d182a99f26b3c37254f345552e43acf5febf85996ffb9ff49d043fef57ae00"
SOURCE_ZIP_SHA256 = "33b0bd2e92b801f796b326d176ca9ddc75118a2024b290d319d3315bea773b5a"
SOURCE_CONCEPT_SHA256 = "2d79847658d9cdd0cb9d63f1c56e454cdde487253e3832fc01e3e67a74f4e0f9"
SOURCE_INSTITUTION_SHA256 = "b80c2cc8d5c4760b589d307c0a581f6418d829e44d5e83e82b4861062bf229a8"
OBSERVED_AT = datetime(2026, 10, 4, 18, 36, 20, tzinfo=UTC)
HEADERS = {
    "sh_datos_40.fixture.csv": HISTORICAL_SERIES_HEADER.encode("ascii"),
    "cat_conceptos_40.fixture.csv": CONCEPT_CATALOG_HEADER.encode("utf-8"),
    "cat_instituciones_40.fixture.csv": INSTITUTION_CATALOG_HEADER.encode("utf-8"),
}
DISTRACTOR_REASONS = frozenset(
    {
        "aggregate_entity",
        "group_aggregate",
        "non_target_institution",
        "non_target_concept",
        "out_of_window_period",
        "blank_non_target_valor",
        "scientific_valor",
        "float_artifact_valor",
        "period_min_200012",
        "period_max_202607",
    }
)


def _manifest() -> dict[str, object]:
    return json.loads((FIXTURE_DIR / "manifest.json").read_text(encoding="utf-8"))


def _release() -> ObservedRelease:
    root = Path(__file__).resolve().parents[1]
    bundle = load_config_bundle(root / "config")
    source = next(item for item in bundle.sources.sources if item.code == "cnbv_portfolio")
    adapter = CnbvPortfolioAdapter(source)
    contents = {
        "concept_catalog": (FIXTURE_DIR / "cat_conceptos_40.fixture.csv").read_bytes(),
        "institution_catalog": (FIXTURE_DIR / "cat_instituciones_40.fixture.csv").read_bytes(),
        "historical_series_data": (FIXTURE_DIR / "sh_datos_40.fixture.zip").read_bytes(),
    }
    validated = []
    for artifact in adapter.discover().artifacts:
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
            observed_at=OBSERVED_AT,
        )
        downloaded = DownloadedArtifact(
            url=artifact.original_url,
            content=content,
            content_type=content_type,
            observation=observation,
        )
        validated.append(adapter.validate(artifact, downloaded))
    return ObservedRelease.from_validated_artifacts(adapter.discover(), validated)


def _assert_crlf_text(payload: bytes, header: bytes) -> None:
    assert not payload.startswith(b"\xef\xbb\xbf")
    assert b"\x00" not in payload
    assert payload.endswith(b"\r\n")
    stripped = payload.replace(b"\r\n", b"")
    assert b"\n" not in stripped
    assert b"\r" not in stripped
    assert payload.startswith(header + b"\r\n")


def test_pr20_fixture_bytes_match_the_manifest() -> None:
    manifest = _manifest()
    assert manifest["schema"] == "cnbv_pr20_parser_compatibility_fixture.v1"
    assert manifest["purpose"] == "parser_compatibility_fixture"
    assert manifest["not_publication_evidence"] is True
    assert manifest["zip_container_is_source_artifact"] is False
    assert manifest["source_release_identity_hash"] == SOURCE_RELEASE
    assert manifest["source_identity_scheme"] == "cnbv_portfolio.observed_artifact_set.v1"
    assert manifest["source_historical_zip_sha256"] == SOURCE_ZIP_SHA256
    assert manifest["source_concept_catalog_sha256"] == SOURCE_CONCEPT_SHA256
    assert manifest["source_institution_catalog_sha256"] == SOURCE_INSTITUTION_SHA256
    assert manifest["source_historical_member_name"] == "sh_datos_40.csv"
    assert manifest["source_historical_data_row_count"] == 13964445
    assert manifest["source_period_min"] == "200012"
    assert manifest["source_period_max"] == "202607"
    assert manifest["fixture_selected_target_row_count"] == 72
    records = manifest["fixture_files"]
    assert isinstance(records, list)
    names = {record["name"] for record in records}
    assert names == set(HEADERS) | {"sh_datos_40.fixture.zip"}
    for record in records:
        payload = (FIXTURE_DIR / str(record["name"])).read_bytes()
        assert hashlib.sha256(payload).hexdigest() == record["sha256"]
        assert len(payload) == record["byte_length"]
        assert record["source_artifact"] is False
        assert record["sha256"] != SOURCE_ZIP_SHA256
        if str(record["name"]).endswith(".csv"):
            _assert_crlf_text(payload, HEADERS[str(record["name"])])


def test_pr20_fixture_parse_matches_the_full_source_selection() -> None:
    manifest = _manifest()
    result = parse_three_period_slice(_release())
    rows = manifest["historical_rows"]
    assert isinstance(rows, list)
    assert len(rows) == manifest["fixture_historical_row_count"] == 79
    assert manifest["fixture_distractor_count"] == 7
    selected = [row for row in rows if "selected_target" in row["reason_tags"]]
    distractors = [row for row in rows if "selected_target" not in row["reason_tags"]]
    assert len(selected) == 72
    assert len(distractors) == 7
    observed_reasons = {tag for row in distractors for tag in row["reason_tags"]}
    assert observed_reasons >= DISTRACTOR_REASONS
    periods = {row["source_identity"][3] for row in rows}
    assert periods >= {"200012", "202607"}
    assert result.release_identity_hash != SOURCE_RELEASE
    assert result.identity_scheme == "cnbv_portfolio.observed_artifact_set.v1"
    assert result.historical_scan.data_row_count == 79
    member = (FIXTURE_DIR / "sh_datos_40.fixture.csv").read_bytes()
    assert result.historical_scan.stream_result.decompressed_size == len(member)
    assert result.historical_scan.stream_result.crc32 == zlib.crc32(member) & 0xFFFFFFFF
    assert result.historical_scan.stream_result.member_name == "sh_datos_40.csv"
    assert result.source_period_min.raw == "200012"
    assert result.source_period_max.raw == "202607"
    assert len(result.concept_catalog_rows) == 3
    assert len(result.institution_catalog_rows) == 4
    assert tuple(row.catalog_key[1] for row in result.concept_catalog_rows) == (
        THREE_PERIOD_SELECTION.concepts
    )
    assert tuple(row.catalog_key[1] for row in result.institution_catalog_rows) == (
        THREE_PERIOD_SELECTION.institutions
    )
    assert len(result.rows) == 72
    saldo_by_key: dict[tuple[str, str, str, str], set[str]] = {}
    encoded: list[str] = []
    assert len(result.rows) == len(selected)
    for parsed, expected in zip(result.rows, selected, strict=True):
        assert list(parsed.source_identity) == expected["source_identity"]
        assert parsed.valor is not None
        assert parsed.valor.raw == expected["raw_valor"]
        assert parsed.valor.value == Decimal(str(expected["raw_valor"]))
        assert parsed.line_number == expected["fixture_line_number"]
        assert expected["original_source_line_number"] != expected["fixture_line_number"]
        key = (parsed.sector, parsed.idconcepto, parsed.entidad, parsed.periodo.raw)
        saldo_by_key.setdefault(key, set()).add(parsed.saldo)
        encoded.append("|".join((*parsed.source_identity, parsed.valor.raw)))
    assert len(saldo_by_key) == 36
    assert all(value == set(REQUIRED_SALDO_CODES) for value in saldo_by_key.values())
    assert set(saldo_by_key) == set(THREE_PERIOD_SELECTION.conceptual_keys())
    digest = hashlib.sha256("\n".join(encoded).encode("ascii")).hexdigest()
    assert digest == manifest["selected_identity_raw_sha256"]
    originals = [row["original_source_line_number"] for row in rows]
    assert originals == sorted(originals)
    assert len(set(originals)) == len(originals)
