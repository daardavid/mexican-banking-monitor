"""Multi-regulator readiness integration tests using a synthetic regulator (ADR 0022)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from pathlib import Path

import psycopg
import pytest
from synthetic_regulator import (
    ARTIFACT_FILENAME,
    ARTIFACT_URL,
    SOURCE_CODE,
    SyntheticBank,
    SyntheticConcept,
    SyntheticConfig,
    build_synthetic_csv,
    load_synthetic_regulator,
    parse_synthetic_csv,
)
from test_metric_engine import (
    _backfill_two_months,
    _bundle_and_source,
    _calculate,
    _metric_by_code,
    _publish,
)
from test_phase7_scenarios import _head_decision_id
from test_regulatory_slice import _rows, _scalar

from mx_bank_monitor.domain.metric_engine import round_half_even
from mx_bank_monitor.ingestion.artifacts import (
    LocalArtifactStore,
    StorageBackend,
    StoredArtifact,
    StoredArtifactLocation,
)
from mx_bank_monitor.persistence.public_metrics import PublicationReport, publish_bank_metrics
from mx_bank_monitor.persistence.regulatory_slice import record_human_decision

pytestmark = pytest.mark.usefixtures("first_reviewed_banks")

CNBV_BANKS: tuple[str, ...] = ("bbva_mexico", "banorte", "banco_azteca", "banregio")
CNBV_ALL_INSTITUTIONS: tuple[str, ...] = (*CNBV_BANKS, "banca_multiple_total")
CNBV_OVERRIDES: dict[tuple[str, str, str, str], str] = {
    ("202606", "040012", "40100185", "130"): "2500000000.0",
    ("202606", "040012", "40100085", "130"): "2000000000.0",
}
EXPECTED_SYNTH_RATIOS: dict[tuple[str, date], Decimal] = {
    ("synth_bank_alpha", date(2026, 5, 31)): Decimal("0.750000000000000000"),
    ("synth_bank_alpha", date(2026, 6, 30)): Decimal("0.900000001000000000"),
    ("synth_bank_beta", date(2026, 5, 31)): Decimal("0.333333333333333333"),
    ("synth_bank_beta", date(2026, 6, 30)): Decimal("0.666666666666666667"),
}
STABLE_TABLES: tuple[str, ...] = (
    "evidence.regulators",
    "evidence.sources",
    "evidence.source_definition_versions",
    "evidence.source_releases",
    "evidence.source_artifacts",
    "registry.institutions",
    "registry.institution_definition_versions",
    "registry.regulatory_registrations",
    "registry.regulatory_concepts",
    "registry.regulatory_concept_scopes",
    "semantic.concept_mappings",
    "semantic.concept_mapping_versions",
    "reported.reported_facts",
    "audit.review_decisions",
    "metrics.metric_observations",
    "metrics.metric_observation_inputs",
)


def _cnbv_snapshot(url: str) -> dict[str, list[tuple[object, ...]]]:
    """Capture every CNBV definition, fact, observation, and published row."""
    queries: dict[str, str] = {
        "regulator": (
            "select regulator_id, regulator_code, name, country "
            "from evidence.regulators where regulator_code = 'cnbv'"
        ),
        "sources": (
            "select s.source_id, s.source_code, v.definition_version, v.config_hash, v.lifecycle "
            "from evidence.sources as s "
            "join evidence.regulators as r using (regulator_id) "
            "join evidence.source_definition_versions as v using (source_id) "
            "where r.regulator_code = 'cnbv' order by s.source_code, v.definition_version"
        ),
        "institutions": (
            "select i.institution_id, i.institution_code, v.definition_version, "
            "v.canonical_label, v.definition_hash, r.registration_type, r.registration_code "
            "from registry.institutions as i "
            "join registry.institution_definition_versions as v using (institution_id) "
            "join registry.regulatory_registrations as r using (institution_id) "
            "join evidence.regulators as reg using (regulator_id) "
            "where reg.regulator_code = 'cnbv' "
            "order by i.institution_code, v.definition_version, r.registration_code"
        ),
        "scopes": (
            "select s.reporting_scope_id, s.scope_code, v.definition_version, v.definition_hash "
            "from registry.reporting_scopes as s "
            "join registry.reporting_scope_versions as v using (reporting_scope_id) "
            "order by s.scope_code, v.definition_version"
        ),
        "regulatory_concepts": (
            "select c.regulatory_concept_id, c.external_code, c.definition_version, "
            "c.definition_hash "
            "from registry.regulatory_concepts as c "
            "join evidence.sources as s using (source_id) "
            "join evidence.regulators as r using (regulator_id) "
            "where r.regulator_code = 'cnbv' order by c.external_code, c.definition_version"
        ),
        "canonical_concepts": (
            "select c.canonical_concept_id, c.concept_code, v.definition_version, "
            "v.definition_hash "
            "from semantic.canonical_concepts as c "
            "join semantic.canonical_concept_versions as v using (canonical_concept_id) "
            "order by c.concept_code, v.definition_version"
        ),
        "mappings": (
            "select m.concept_mapping_id, v.concept_mapping_version_id, v.definition_version, "
            "v.definition_hash "
            "from semantic.concept_mappings as m "
            "join semantic.concept_mapping_versions as v using (concept_mapping_id) "
            "join registry.regulatory_concepts as rc using (regulatory_concept_id) "
            "join evidence.sources as s using (source_id) "
            "join evidence.regulators as r using (regulator_id) "
            "where r.regulator_code = 'cnbv' order by m.concept_mapping_id, v.definition_version"
        ),
        "metrics": (
            "select d.metric_code, v.definition_version, v.definition_hash "
            "from metrics.metric_definitions as d "
            "join metrics.metric_definition_versions as v using (metric_definition_id) "
            "order by d.metric_code, v.definition_version"
        ),
        "facts": (
            "select f.reported_fact_id, f.regulatory_registration_id, f.regulatory_concept_id, "
            "f.reporting_scope_id, f.period_end, f.raw_value, f.parsed_value, f.fact_key_hash "
            "from reported.reported_facts as f "
            "join evidence.regulators as r using (regulator_id) "
            "where r.regulator_code = 'cnbv' order by f.reported_fact_id"
        ),
        "canonical_observations": (
            "select o.reported_fact_id, i.institution_code, o.concept_code, o.period_end, "
            "o.canonical_value, o.comparability "
            "from semantic.canonical_observations_v2 as o "
            "join registry.institutions as i using (institution_id) "
            "where i.institution_code = any(%s) "
            "order by i.institution_code, o.concept_code, o.period_end"
        ),
        "metric_observations": (
            "select o.metric_observation_id, i.institution_code, o.period_end, o.metric_value, "
            "o.input_set_hash "
            "from metrics.metric_observations as o "
            "join registry.institutions as i using (institution_id) "
            "where i.institution_code = any(%s) "
            "order by o.metric_observation_id"
        ),
        "public_rows": (
            "select metric_code, institution_code, period_end, metric_observation_id, "
            "metric_value, comparability, inputs, published_at "
            "from public.regulatory_bank_metrics_v1 "
            "where institution_code = any(%s) "
            "order by metric_code, institution_code, period_end"
        ),
    }
    snap: dict[str, list[tuple[object, ...]]] = {}
    for name, query in queries.items():
        if "%s" in query:
            snap[name] = _rows(url, query, (list(CNBV_ALL_INSTITUTIONS),))
        else:
            snap[name] = _rows(url, query)
    return snap


def _table_counts(url: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in STABLE_TABLES:
        value = _scalar(url, f"select count(*) from {table}")
        assert type(value) is int
        counts[table] = value
    return counts


def test_synthetic_csv_parser_returns_exact_decimals_and_locators() -> None:
    csv_bytes = build_synthetic_csv()
    rows = parse_synthetic_csv(csv_bytes)
    assert len(rows) == 8
    first = rows[0]
    assert first.institution_code == "SYN-01"
    assert first.concept_code == "SYN_LOANS"
    assert first.month == "2026-05"
    assert first.period_end == date(2026, 5, 31)
    assert type(first.amount) is Decimal
    assert first.amount == Decimal("300000000.00")
    assert first.locator == {
        "file": ARTIFACT_FILENAME,
        "line": 2,
        "row": {
            "reporting_month": "2026-05",
            "bank_reg_code": "SYN-01",
            "line_code": "SYN_LOANS",
        },
    }

    bad_currency = csv_bytes.replace(b";MXN;", b";USD;", 1)
    with pytest.raises(ValueError, match="currency must be MXN"):
        parse_synthetic_csv(bad_currency)


def test_second_regulator_shares_core_without_migrations_or_cnbv_changes(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    store = LocalArtifactStore(tmp_path)
    loans_to_deposits = _metric_by_code("loans_to_deposits")

    # 1. Seed CNBV definitions, two months of CNBV facts, metrics, and public rows.
    _backfill_two_months(migrated_database_url, store, overrides=CNBV_OVERRIDES)
    cnbv_calc = _calculate(migrated_database_url, loans_to_deposits)
    assert (cnbv_calc.status, cnbv_calc.created, cnbv_calc.reused, cnbv_calc.skipped) == (
        "succeeded",
        8,
        0,
        (),
    )
    with psycopg.connect(migrated_database_url) as connection:
        assert publish_bank_metrics(connection) == PublicationReport(8, 0, 0)
    cnbv_before = _cnbv_snapshot(migrated_database_url)

    # 2. Load the synthetic regulator into the same migrated database.
    synth_csv = build_synthetic_csv()
    synth_sha256 = sha256(synth_csv).hexdigest()
    with psycopg.connect(migrated_database_url) as connection:
        first_load = load_synthetic_regulator(connection, store, csv_bytes=synth_csv)
    assert (first_load.status, first_load.facts_inserted, first_load.facts_unchanged) == (
        "succeeded",
        8,
        0,
    )

    # 3. Synthetic facts become canonical observations through both v1 and v2 views.
    diff_count = _scalar(
        migrated_database_url,
        "select count(*) from ("
        "(select * from semantic.canonical_observations_v1 "
        "except all select * from semantic.canonical_observations_v2) "
        "union all "
        "(select * from semantic.canonical_observations_v2 "
        "except all select * from semantic.canonical_observations_v1)"
        ") as diff",
    )
    assert diff_count == 0
    synth_canonical = _rows(
        migrated_database_url,
        "select i.institution_code, o.concept_code, o.period_end, o.canonical_value, "
        "o.comparability, o.canonical_unit_code "
        "from semantic.canonical_observations_v2 as o "
        "join registry.institutions as i using (institution_id) "
        "where i.institution_code in ('synth_bank_alpha', 'synth_bank_beta') "
        "order by i.institution_code, o.period_end, o.concept_code",
    )
    assert synth_canonical == [
        (
            "synth_bank_alpha",
            "gross_loans",
            date(2026, 5, 31),
            Decimal("300000000.00"),
            "EXACT",
            "MXN",
        ),
        (
            "synth_bank_alpha",
            "traditional_deposits",
            date(2026, 5, 31),
            Decimal("400000000.00"),
            "EXACT",
            "MXN",
        ),
        (
            "synth_bank_alpha",
            "gross_loans",
            date(2026, 6, 30),
            Decimal("450000000.50"),
            "EXACT",
            "MXN",
        ),
        (
            "synth_bank_alpha",
            "traditional_deposits",
            date(2026, 6, 30),
            Decimal("500000000.00"),
            "EXACT",
            "MXN",
        ),
        (
            "synth_bank_beta",
            "gross_loans",
            date(2026, 5, 31),
            Decimal("100000000.00"),
            "EXACT",
            "MXN",
        ),
        (
            "synth_bank_beta",
            "traditional_deposits",
            date(2026, 5, 31),
            Decimal("300000000.00"),
            "EXACT",
            "MXN",
        ),
        (
            "synth_bank_beta",
            "gross_loans",
            date(2026, 6, 30),
            Decimal("200000000.00"),
            "EXACT",
            "MXN",
        ),
        (
            "synth_bank_beta",
            "traditional_deposits",
            date(2026, 6, 30),
            Decimal("300000000.00"),
            "EXACT",
            "MXN",
        ),
    ]

    # 4. calculate_metric calculates loans_to_deposits for both regulators with exact numbers.
    both_calc = _calculate(migrated_database_url, loans_to_deposits)
    assert (both_calc.status, both_calc.created, both_calc.reused, both_calc.skipped) == (
        "succeeded",
        4,
        8,
        (),
    )
    assert (
        _scalar(
            migrated_database_url,
            "select count(*) from metrics.metric_observations as o "
            "join registry.institutions as i using (institution_id) "
            "where i.institution_code = 'banca_multiple_total'",
        )
        == 0
    )

    stored_values = {
        (str(inst), period_end): val
        for inst, period_end, val in _rows(
            migrated_database_url,
            "select i.institution_code, o.period_end, o.metric_value "
            "from metrics.metric_observations as o "
            "join registry.institutions as i using (institution_id)",
        )
        if isinstance(period_end, date) and isinstance(val, Decimal)
    }
    assert len(stored_values) == 12
    for key, expected in EXPECTED_SYNTH_RATIOS.items():
        assert stored_values[key] == expected
    assert stored_values[("bbva_mexico", date(2026, 6, 30))] == Decimal("1.250000000000000000")

    rebuilt_cnbv = _rows(
        migrated_database_url,
        "select o.metric_value, "
        "max(f.parsed_value) filter (where inp.input_role = 'numerator'), "
        "max(f.parsed_value) filter (where inp.input_role = 'denominator') "
        "from metrics.metric_observations as o "
        "join registry.institutions as i using (institution_id) "
        "join metrics.metric_observation_inputs as inp using (metric_observation_id) "
        "join reported.reported_facts as f using (reported_fact_id) "
        "where i.institution_code = any(%s) "
        "group by o.metric_observation_id",
        (list(CNBV_BANKS),),
    )
    assert len(rebuilt_cnbv) == 8
    for metric_val, loans, deposits in rebuilt_cnbv:
        assert isinstance(loans, Decimal) and isinstance(deposits, Decimal)
        assert metric_val == round_half_even(Fraction(loans) / Fraction(deposits), 18)

    # 5. publish_bank_metrics publishes all 12 rows with exact per-regulator lineage.
    with psycopg.connect(migrated_database_url) as connection:
        pub = publish_bank_metrics(connection)
    assert pub == PublicationReport(inserted=4, removed=0, unchanged=8)

    with psycopg.connect(migrated_database_url) as connection, connection.transaction():
        connection.execute("set local role anon")
        assert connection.execute(
            "select count(*) from public.regulatory_bank_metrics_v1"
        ).fetchone() == (12,)

    alpha_inputs = _scalar(
        migrated_database_url,
        "select inputs from public.regulatory_bank_metrics_v1 "
        "where metric_code = 'loans_to_deposits' "
        "and institution_code = 'synth_bank_alpha' and period_end = date '2026-06-30'",
    )
    assert isinstance(alpha_inputs, list) and len(alpha_inputs) == 2
    for entry, role, concept_code, src_concept, val in (
        (alpha_inputs[0], "denominator", "traditional_deposits", "SYN_DEPOSITS", "500000000.00"),
        (alpha_inputs[1], "numerator", "gross_loans", "SYN_LOANS", "450000000.50"),
    ):
        assert entry["role"] == role
        assert entry["concept_code"] == concept_code
        assert entry["institution_code"] == "synth_bank_alpha"
        assert entry["value"] == val
        assert entry["source_code"] == SOURCE_CODE
        assert entry["registration_code"] == "SYN-01"
        assert entry["source_concept_code"] == src_concept
        assert entry["source_url"] == ARTIFACT_URL
        assert entry["source_sha256"] == synth_sha256
        assert entry["source_locator"]["file"] == ARTIFACT_FILENAME

    bbva_inputs = _scalar(
        migrated_database_url,
        "select inputs from public.regulatory_bank_metrics_v1 "
        "where metric_code = 'loans_to_deposits' "
        "and institution_code = 'bbva_mexico' and period_end = date '2026-06-30'",
    )
    assert isinstance(bbva_inputs, list) and len(bbva_inputs) == 2
    assert {item["source_code"] for item in bbva_inputs} == {"cnbv_portfolio"}
    assert {item["registration_code"] for item in bbva_inputs} == {"040012"}

    # Verify the cataloged synthetic artifact is readable and valid in LocalArtifactStore.
    storage_row = _rows(
        migrated_database_url,
        "select storage_backend, storage_bucket, storage_key, sha256, byte_length "
        "from evidence.source_artifacts where source_artifact_id = %s",
        (first_load.source_artifact_id,),
    )
    assert len(storage_row) == 1
    backend, bucket, key, digest, byte_len = storage_row[0]
    assert backend == "local" and bucket is None and isinstance(key, str)
    assert digest == synth_sha256 and byte_len == len(synth_csv)
    stored_artifact = StoredArtifact(
        location=StoredArtifactLocation(StorageBackend.LOCAL, None, key),
        sha256=digest,
        byte_length=byte_len,
    )
    store.verify(stored_artifact)
    assert store.get(stored_artifact.location) == synth_csv

    # 6. A second load of the same synthetic data adds nothing except an audited no_change run.
    counts_before_reload = _table_counts(migrated_database_url)
    with psycopg.connect(migrated_database_url) as connection:
        second_load = load_synthetic_regulator(connection, store, csv_bytes=synth_csv)
    assert (second_load.status, second_load.facts_inserted, second_load.facts_unchanged) == (
        "no_change",
        0,
        8,
    )
    assert _table_counts(migrated_database_url) == counts_before_reload
    repeat_calc = _calculate(migrated_database_url, loans_to_deposits)
    assert (repeat_calc.status, repeat_calc.created, repeat_calc.reused) == ("no_change", 0, 12)
    with psycopg.connect(migrated_database_url) as connection:
        assert publish_bank_metrics(connection) == PublicationReport(0, 0, 12)

    # 7. Revoking a synthetic fact withdraws only its bank and month.
    alpha_june_loans = _scalar(
        migrated_database_url,
        "select o.reported_fact_id from semantic.canonical_observations_v2 as o "
        "join registry.institutions as i using (institution_id) "
        "where i.institution_code = 'synth_bank_alpha' "
        "and o.concept_code = 'gross_loans' and o.period_end = date '2026-06-30'",
    )
    assert type(alpha_june_loans) is int
    head_id = _head_decision_id(migrated_database_url, alpha_june_loans)
    with psycopg.connect(migrated_database_url) as connection:
        record_human_decision(
            connection,
            reported_fact_id=alpha_june_loans,
            decision="REVOKE",
            actor_key="analyst_one",
            reason="Withdrawing synthetic loan balance for test.",
            expected_head_decision_id=head_id,
        )

    remaining_public = _rows(
        migrated_database_url,
        "select institution_code, period_end from public.regulatory_bank_metrics_v1 "
        "order by institution_code, period_end",
    )
    assert len(remaining_public) == 11
    assert ("synth_bank_alpha", date(2026, 6, 30)) not in remaining_public
    assert ("synth_bank_alpha", date(2026, 5, 31)) in remaining_public
    assert ("synth_bank_beta", date(2026, 5, 31)) in remaining_public
    assert ("synth_bank_beta", date(2026, 6, 30)) in remaining_public
    with psycopg.connect(migrated_database_url) as connection:
        assert publish_bank_metrics(connection) == PublicationReport(0, 0, 11)

    # 8. Every CNBV definition, fact, observation, and published row stayed identical.
    assert _cnbv_snapshot(migrated_database_url) == cnbv_before


def test_two_regulators_may_share_registration_and_concept_codes_without_mixing(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    store = LocalArtifactStore(tmp_path)
    loans_to_deposits = _metric_by_code("loans_to_deposits")
    _backfill_two_months(migrated_database_url, store, overrides=CNBV_OVERRIDES)

    # Reuse CNBV's exact BBVA registration code ("040012") and concept codes ("40100185",
    # "40100085") under synth_reg.
    colliding_config = SyntheticConfig(
        banks=(
            SyntheticBank("synth_bank_shared_code", "Synthetic Bank Shared Code", "040012"),
        ),
        concepts=(
            SyntheticConcept("40100185", "Synthetic Loans Colliding Code", "gross_loans"),
            SyntheticConcept(
                "40100085", "Synthetic Deposits Colliding Code", "traditional_deposits"
            ),
        ),
    )
    colliding_csv = build_synthetic_csv(
        (
            ("2026-06", "040012", "40100185", "100000000.00"),
            ("2026-06", "040012", "40100085", "400000000.00"),
        )
    )
    colliding_sha256 = sha256(colliding_csv).hexdigest()

    with psycopg.connect(migrated_database_url) as connection:
        load_synthetic_regulator(
            connection,
            store,
            csv_bytes=colliding_csv,
            config=colliding_config,
        )

    report = _calculate(migrated_database_url, loans_to_deposits)
    # May has 4 CNBV banks; synth_bank_shared_code has no May facts so it is reported as skipped.
    assert report.created == 9
    assert [(item.institution_code, item.period_end, item.reason) for item in report.skipped] == [
        ("synth_bank_shared_code", date(2026, 5, 31), "missing_input")
    ]
    with psycopg.connect(migrated_database_url) as connection:
        assert publish_bank_metrics(connection) == PublicationReport(9, 0, 0)

    june_rows = {
        str(inst): (val, inputs)
        for inst, val, inputs in _rows(
            migrated_database_url,
            "select institution_code, metric_value, inputs "
            "from public.regulatory_bank_metrics_v1 "
            "where metric_code = 'loans_to_deposits' and period_end = date '2026-06-30' "
            "and institution_code in ('bbva_mexico', 'synth_bank_shared_code')",
        )
    }
    assert set(june_rows) == {"bbva_mexico", "synth_bank_shared_code"}
    bbva_val, bbva_inputs = june_rows["bbva_mexico"]
    synth_val, synth_inputs = june_rows["synth_bank_shared_code"]
    assert bbva_val == Decimal("1.250000000000000000")
    assert synth_val == Decimal("0.250000000000000000")

    assert isinstance(bbva_inputs, list) and isinstance(synth_inputs, list)
    assert {item["registration_code"] for item in bbva_inputs} == {"040012"}
    assert {item["registration_code"] for item in synth_inputs} == {"040012"}
    assert {item["source_concept_code"] for item in bbva_inputs} == {"40100185", "40100085"}
    assert {item["source_concept_code"] for item in synth_inputs} == {"40100185", "40100085"}
    assert {item["source_code"] for item in bbva_inputs} == {"cnbv_portfolio"}
    assert {item["source_code"] for item in synth_inputs} == {SOURCE_CODE}
    assert {item["source_sha256"] for item in synth_inputs} == {colliding_sha256}
    assert {item["source_sha256"] for item in bbva_inputs} != {colliding_sha256}

    # Revoking the colliding synthetic fact leaves BBVA México's published row untouched.
    synth_fact_id = _scalar(
        migrated_database_url,
        "select o.reported_fact_id from semantic.canonical_observations_v2 as o "
        "join registry.institutions as i using (institution_id) "
        "where i.institution_code = 'synth_bank_shared_code' "
        "and o.concept_code = 'gross_loans' and o.period_end = date '2026-06-30'",
    )
    assert type(synth_fact_id) is int
    with psycopg.connect(migrated_database_url) as connection:
        record_human_decision(
            connection,
            reported_fact_id=synth_fact_id,
            decision="REVOKE",
            actor_key="analyst_one",
            reason="Revoking colliding synthetic fact.",
            expected_head_decision_id=_head_decision_id(migrated_database_url, synth_fact_id),
        )

    assert _rows(
        migrated_database_url,
        "select institution_code, metric_value from public.regulatory_bank_metrics_v1 "
        "where period_end = date '2026-06-30' "
        "and institution_code in ('bbva_mexico', 'synth_bank_shared_code')",
    ) == [("bbva_mexico", Decimal("1.250000000000000000"))]


def _load_only_synthetic(
    url: str,
    store: LocalArtifactStore,
    rows: tuple[tuple[str, str, str, str], ...],
    *,
    banks: tuple[SyntheticBank, ...],
) -> None:
    bundle, _ = _bundle_and_source()
    with psycopg.connect(url) as connection:
        _publish(connection, bundle)
    config = SyntheticConfig(banks=banks)
    with psycopg.connect(url) as connection:
        load_synthetic_regulator(
            connection, store, csv_bytes=build_synthetic_csv(rows), config=config
        )


def _metric_months(url: str, metric_code: str) -> list[tuple[object, ...]]:
    return _rows(
        url,
        "select i.institution_code, o.period_end, o.metric_value "
        "from metrics.metric_observations as o "
        "join metrics.metric_definition_versions as v using (metric_definition_version_id) "
        "join metrics.metric_definitions as d using (metric_definition_id) "
        "join registry.institutions as i using (institution_id) "
        "where d.metric_code = %s order by i.institution_code, o.period_end",
        (metric_code,),
    )


ALPHA = SyntheticBank("synth_bank_alpha", "Synthetic Bank Alpha", "SYN-01")
SYNTH_TOTAL = SyntheticBank("synth_total", "Synthetic Total", "SYN-99")


def test_a_month_known_only_by_the_second_regulator_is_calculated(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _load_only_synthetic(
        migrated_database_url,
        LocalArtifactStore(tmp_path),
        (
            ("2026-05", "SYN-01", "SYN_LOANS", "300.00"),
            ("2026-05", "SYN-01", "SYN_DEPOSITS", "400.00"),
        ),
        banks=(ALPHA,),
    )
    report = _calculate(migrated_database_url, _metric_by_code("loans_to_deposits"))

    assert report.created == 1
    assert _metric_months(migrated_database_url, "loans_to_deposits") == [
        ("synth_bank_alpha", date(2026, 5, 31), Decimal("0.750000000000000000"))
    ]
    # Known limit (ADR 0022): without a subject perimeter, the CNBV banks are expected too.
    assert {item.institution_code for item in report.skipped} == set(CNBV_BANKS)


def test_growth_of_the_second_regulator_starts_with_its_banks_and_not_its_total(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _load_only_synthetic(
        migrated_database_url,
        LocalArtifactStore(tmp_path),
        (
            ("2024-05", "SYN-99", "SYN_LOANS", "900.00"),
            ("2025-05", "SYN-01", "SYN_LOANS", "200.00"),
            ("2026-05", "SYN-01", "SYN_LOANS", "250.00"),
        ),
        banks=(ALPHA, SYNTH_TOTAL),
    )
    with psycopg.connect(migrated_database_url) as connection, connection.transaction():
        connection.execute(
            "insert into registry.regulatory_registrations ("
            "institution_id, institution_definition_version_id, regulator_id, "
            "registration_type, registration_code, valid_from, valid_to"
            ") select reg.institution_id, reg.institution_definition_version_id, "
            "reg.regulator_id, 'cnbv_aggregate_code', 'SYN-TOTAL', "
            "date '2024-01-01', date '2026-12-31' "
            "from registry.regulatory_registrations as reg "
            "join registry.institutions as inst using (institution_id) "
            "where inst.institution_code = 'synth_total'"
        )
    report = _calculate(migrated_database_url, _metric_by_code("loans_yoy_growth"))

    assert _metric_months(migrated_database_url, "loans_yoy_growth") == [
        ("synth_bank_alpha", date(2026, 5, 31), Decimal("0.250000000000000000"))
    ]
    # The total has data one year before May 2025. It must not open that month for any bank.
    assert {item.period_end for item in report.skipped} == {date(2026, 5, 31)}
