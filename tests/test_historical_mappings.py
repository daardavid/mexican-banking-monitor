"""The reviewed mappings decide which loaded months can produce a metric."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from test_backfill import (
    _publish_definitions,
    _synthetic_concept_catalog_csv,
    _synthetic_historical_csv,
)
from test_metric_engine import _calculate
from test_regulatory_slice import GIT_SHA, _build_outcome, _bundle_and_source, _rows

from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.ingestion.cnbv_period_window import MIN_BACKFILL_PERIOD
from mx_bank_monitor.persistence.backfill import run_backfill

pytestmark = pytest.mark.usefixtures("first_reviewed_banks")

MAPPING_VERSION = {
    "gross_loans": 3,
    "traditional_deposits": 3,
    "net_income_ytd": 3,
    "loans_stages_1_2": 1,
    "loans_stage_3": 1,
    "total_assets": 1,
    "shareholders_equity": 1,
}
FIRST_MAPPED_DAY = {
    "gross_loans": date(2022, 1, 1),
    "traditional_deposits": date(2022, 1, 1),
    # In 2022 banks could still choose between two interest methods.
    "net_income_ytd": date(2023, 1, 1),
    "loans_stages_1_2": date(2022, 1, 1),
    "loans_stage_3": date(2022, 1, 1),
    # Only profitability uses them, and it needs net income.
    "total_assets": date(2023, 1, 1),
    "shareholders_equity": date(2023, 1, 1),
}
MONTHS = ("202201", "202312", "202412", "202501", "202601")


def _earlier_batch(version: int, first_day: date) -> Callable[[dict[str, Any]], None]:
    """Rebuild the historical v3 mappings as an earlier batch published them."""

    def edit(documents: dict[str, Any]) -> None:
        for item in documents["mappings"]["mappings"]:
            if item["definition_version"] > version:
                item["definition_version"] = version
                item["valid_from"] = first_day

    return edit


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


def test_every_mapping_is_exact_open_and_starts_on_its_reviewed_day() -> None:
    bundle, _ = _bundle_and_source()
    mappings = bundle.mappings.mappings

    assert {
        item.canonical_concept_code: item.valid_from for item in mappings
    } == FIRST_MAPPED_DAY
    for item in mappings:
        assert item.definition_version == MAPPING_VERSION[item.canonical_concept_code]
        assert item.valid_to is None
        assert item.comparability.value == "EXACT"
        assert item.lifecycle.value == "active"
        assert item.reporting_scope_code == "individual_legal_entity"


def test_no_mapping_starts_before_the_first_month_that_may_be_loaded() -> None:
    assert min(FIRST_MAPPED_DAY.values()).strftime("%Y%m") == MIN_BACKFILL_PERIOD


def test_historical_batch_adds_the_new_months_and_keeps_the_earlier_ones(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _publish_definitions(migrated_database_url, _earlier_batch(1, date(2026, 1, 1)))
    bundle, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        run_backfill(
            connection,
            _build_outcome(
                source,
                historical_csv=_synthetic_historical_csv(MONTHS),
                concept_csv=_synthetic_concept_catalog_csv(),
            ),
            LocalArtifactStore(tmp_path),
            source=source,
            git_sha=GIT_SHA,
            periods=MONTHS,
        )
    metric = bundle.metrics.metrics[0]
    _calculate(migrated_database_url, metric)
    before = _current_metrics(migrated_database_url)
    assert list(before) == ["202601"]

    _publish_definitions(migrated_database_url, _earlier_batch(2, date(2025, 1, 1)))
    _publish_definitions(migrated_database_url)
    _calculate(migrated_database_url, metric)
    after = _current_metrics(migrated_database_url)
    assert after["202601"] == before["202601"]
    assert list(after) == list(MONTHS)
    assert all(len(banks) == 4 for banks in after.values())

    income_months = _rows(
        migrated_database_url,
        "select distinct to_char(period_end, 'YYYYMM') from semantic.canonical_observations_v2 "
        "where concept_code = 'net_income_ytd' order by 1",
    )
    assert [row[0] for row in income_months] == [month for month in MONTHS if month >= "202301"]
