"""The reviewed mappings decide which loaded months can produce a metric."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
from test_backfill import _publish_definitions, _synthetic_historical_csv
from test_metric_engine import _calculate
from test_regulatory_slice import GIT_SHA, _build_outcome, _bundle_and_source, _rows

from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.ingestion.cnbv_period_window import MIN_BACKFILL_PERIOD
from mx_bank_monitor.persistence.backfill import run_backfill

FIRST_MAPPED_DAY = date(2022, 1, 1)
MONTHS = ("202201", "202312", "202412", "202501", "202601")


def _first_reviewed_year_only(documents: dict[str, Any]) -> None:
    """Rebuild the mappings as first published, before any historical batch."""
    for item in documents["mappings"]["mappings"]:
        item["definition_version"] = 1
        item["valid_from"] = date(2026, 1, 1)


def _current_metrics(database_url: str) -> dict[str, dict[UUID, Decimal]]:
    """Return the current values per month and bank. Superseded observations do not count."""
    months: dict[str, dict[UUID, Decimal]] = {}
    for month, institution_id, value in _rows(
        database_url,
        "select to_char(period_end, 'YYYYMM'), institution_id, metric_value "
        "from serving.current_metric_observations order by 1",
    ):
        months.setdefault(month, {})[institution_id] = value
    return months


def test_every_mapping_is_exact_open_and_starts_on_the_same_reviewed_day() -> None:
    bundle, _ = _bundle_and_source()
    mappings = bundle.mappings.mappings

    assert {item.canonical_concept_code for item in mappings} == {
        "gross_loans",
        "traditional_deposits",
        "net_income_ytd",
    }
    for item in mappings:
        assert item.valid_from == FIRST_MAPPED_DAY
        assert item.valid_to is None
        assert item.comparability.value == "EXACT"
        assert item.lifecycle.value == "active"
        assert item.reporting_scope_code == "individual_legal_entity"


def test_no_mapping_starts_before_the_first_month_that_may_be_loaded() -> None:
    assert FIRST_MAPPED_DAY.strftime("%Y%m") == MIN_BACKFILL_PERIOD


def test_historical_batch_adds_the_new_months_and_keeps_the_earlier_ones(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _publish_definitions(migrated_database_url, _first_reviewed_year_only)
    bundle, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        run_backfill(
            connection,
            _build_outcome(source, historical_csv=_synthetic_historical_csv(MONTHS)),
            LocalArtifactStore(tmp_path),
            source=source,
            git_sha=GIT_SHA,
            periods=MONTHS,
        )
    metric = bundle.metrics.metrics[0]
    _calculate(migrated_database_url, metric)
    before = _current_metrics(migrated_database_url)
    assert list(before) == ["202601"]

    _publish_definitions(migrated_database_url)
    _calculate(migrated_database_url, metric)
    after = _current_metrics(migrated_database_url)
    assert after["202601"] == before["202601"]
    assert list(after) == list(MONTHS)
