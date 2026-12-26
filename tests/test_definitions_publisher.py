"""Definitions publisher tests against a disposable migrated database."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any, LiteralString

import psycopg
import pytest
from conftest import first_reviewed_bundle
from psycopg import sql

from mx_bank_monitor.config.loader import load_config_bundle
from mx_bank_monitor.config.models import ConfigBundle
from mx_bank_monitor.persistence.definitions import (
    DefinitionPublishError,
    PublishReport,
    canonical_json,
    definition_hash,
    metric_definition_hash,
    publish_definitions,
)

CONFIG = Path(__file__).resolve().parents[1] / "config"
SHA_1 = "1" * 40
SHA_2 = "2" * 40
TABLES = (
    ("evidence", "regulators"),
    ("evidence", "sources"),
    ("evidence", "source_definition_versions"),
    ("registry", "measurement_units"),
    ("registry", "reporting_scopes"),
    ("registry", "reporting_scope_versions"),
    ("registry", "institutions"),
    ("registry", "institution_definition_versions"),
    ("registry", "regulatory_registrations"),
    ("registry", "institution_aliases"),
    ("registry", "institution_cohorts"),
    ("registry", "regulatory_concepts"),
    ("registry", "regulatory_concept_scopes"),
    ("semantic", "canonical_concepts"),
    ("semantic", "canonical_concept_versions"),
    ("semantic", "canonical_concept_version_scopes"),
    ("semantic", "concept_mappings"),
    ("semantic", "concept_mapping_versions"),
    ("metrics", "metric_definitions"),
    ("metrics", "metric_definition_versions"),
    ("metrics", "metric_definition_version_inputs"),
)
type Documents = dict[str, Any]


def _bundle(edit: Callable[[Documents], None] | None = None) -> ConfigBundle:
    bundle = first_reviewed_bundle(load_config_bundle(CONFIG))
    if edit is None:
        return bundle
    documents = deepcopy(bundle.model_dump(exclude_unset=True))
    edit(documents)
    return ConfigBundle.model_validate(documents)


def _editable(items: tuple[dict[str, Any], ...], code: str) -> dict[str, Any]:
    return next(item for item in items if item["code"] == code)


def _publish(url: str, bundle: ConfigBundle, git_sha: str = SHA_1) -> PublishReport:
    with psycopg.connect(url) as connection:
        return publish_definitions(connection, bundle, git_sha=git_sha)


def _counts(url: str) -> dict[str, int]:
    with psycopg.connect(url) as connection:
        counts = {}
        for schema, table in TABLES:
            row = connection.execute(
                sql.SQL("select count(*) from {}").format(sql.Identifier(schema, table))
            ).fetchone()
            assert row is not None
            counts[f"{schema}.{table}"] = row[0]
        return counts


def _rows(url: str, statement: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(url) as connection:
        return connection.execute(statement.encode()).fetchall()


def test_hash_ignores_key_order_and_keeps_exact_text() -> None:
    assert definition_hash({"b": 1, "a": "é"}) == definition_hash({"a": "é", "b": 1})
    assert definition_hash({"a": "é"}) != definition_hash({"a": "e"})
    assert canonical_json({"b": 1, "a": "é"}) == '{"a":"é","b":1}'


def test_first_publish_projects_the_reviewed_definitions(migrated_database_url: str) -> None:
    report = _publish(migrated_database_url, _bundle())

    assert report == PublishReport(inserted=39, reused=0)
    assert _rows(
        migrated_database_url,
        "select i.institution_code, r.registration_code, r.valid_from::text, r.valid_to "
        "from registry.regulatory_registrations r join registry.institutions i "
        "using (institution_id) order by 1",
    ) == [
        ("banca_multiple_total", "5", "2000-12-01", None),
        ("banco_azteca", "040127", "2002-10-01", None),
        ("banorte", "040072", "2000-12-01", None),
        ("banregio", "040058", "2000-12-01", None),
        ("bbva_mexico", "040012", "2000-12-01", None),
    ]
    assert _rows(
        migrated_database_url,
        "select d.metric_code, vi.input_role, i.institution_code, vi.period_offset_months "
        "from metrics.metric_definition_version_inputs vi "
        "join metrics.metric_definition_versions v using (metric_definition_version_id) "
        "join metrics.metric_definitions d using (metric_definition_id) "
        "left join registry.institutions i on i.institution_id = vi.institution_id "
        "order by 1, 2",
    ) == [
        ("delinquency_ratio", "stage_3", None, 0),
        ("delinquency_ratio", "stages_1_2", None, 0),
        ("deposits_market_share", "denominator", "banca_multiple_total", 0),
        ("deposits_market_share", "numerator", None, 0),
        ("deposits_yoy_growth", "base", None, 12),
        ("deposits_yoy_growth", "current", None, 0),
        ("loans_market_share", "denominator", "banca_multiple_total", 0),
        ("loans_market_share", "numerator", None, 0),
        ("loans_to_deposits", "denominator", None, 0),
        ("loans_to_deposits", "numerator", None, 0),
        ("loans_yoy_growth", "base", None, 12),
        ("loans_yoy_growth", "current", None, 0),
        *(
            (metric, f"{role}_m{back:02d}", None, back)
            for metric in ("return_on_assets", "return_on_equity")
            for role, months in (("balance", 12), ("income", 13))
            for back in range(months)
        ),
    ]
    assert _rows(
        migrated_database_url,
        "select r.external_code, s.scope_code, c.concept_code, cv.definition_version, "
        "mv.comparability from semantic.concept_mapping_versions mv "
        "join semantic.concept_mappings m using (concept_mapping_id) "
        "join registry.regulatory_concepts r using (regulatory_concept_id) "
        "join registry.reporting_scopes s on s.reporting_scope_id = m.reporting_scope_id "
        "join semantic.canonical_concepts c on c.canonical_concept_id = m.canonical_concept_id "
        "join semantic.canonical_concept_versions cv using (canonical_concept_version_id) "
        "order by 1",
    ) == [
        ("40100001", "individual_legal_entity", "total_assets", 1, "EXACT"),
        ("40100002", "individual_legal_entity", "shareholders_equity", 1, "EXACT"),
        ("40100013", "individual_legal_entity", "net_income_ytd", 1, "EXACT"),
        ("40100085", "individual_legal_entity", "traditional_deposits", 1, "EXACT"),
        ("40100185", "individual_legal_entity", "gross_loans", 1, "EXACT"),
        ("40100224", "individual_legal_entity", "loans_stages_1_2", 1, "EXACT"),
        ("40100341", "individual_legal_entity", "loans_stage_3", 1, "EXACT"),
    ]
    assert _counts(migrated_database_url)["registry.regulatory_concept_scopes"] == 14
    assert _rows(
        migrated_database_url,
        "select unit_code, multiplier::text from registry.measurement_units order by 1",
    ) == [("MXN", "1"), ("ratio", "1")]


_VERSIONS = """
select 'source', source_definition_version_id, definition_snapshot, config_hash, git_sha
from evidence.source_definition_versions
union all select 'scope', reporting_scope_version_id, definition_snapshot, definition_hash, git_sha
from registry.reporting_scope_versions
union all select 'institution', institution_definition_version_id, definition_snapshot,
    definition_hash, git_sha
from registry.institution_definition_versions
union all select 'regulatory', regulatory_concept_id, definition_snapshot, definition_hash, git_sha
from registry.regulatory_concepts
union all select 'canonical', canonical_concept_version_id, definition_snapshot, definition_hash,
    git_sha
from semantic.canonical_concept_versions
union all select 'mapping', concept_mapping_version_id, definition_snapshot, definition_hash,
    git_sha
from semantic.concept_mapping_versions
union all select 'metric', metric_definition_version_id, definition_snapshot, definition_hash,
    git_sha
from metrics.metric_definition_versions
order by 1, 2
"""


def test_stored_snapshots_reproduce_their_hashes(migrated_database_url: str) -> None:
    _publish(migrated_database_url, _bundle())

    stored = _rows(migrated_database_url, _VERSIONS)
    assert len(stored) == 39
    for kind, _, snapshot, digest, git_sha in stored:
        assert definition_hash(snapshot) == digest
        assert git_sha == SHA_1
        if kind == "mapping":
            assert snapshot["canonical_concept_definition_version"] == 1


def test_republish_changes_nothing(migrated_database_url: str) -> None:
    _publish(migrated_database_url, _bundle())
    before = _counts(migrated_database_url), _rows(migrated_database_url, _VERSIONS)

    assert _publish(migrated_database_url, _bundle(), SHA_2) == PublishReport(0, 39)
    assert (_counts(migrated_database_url), _rows(migrated_database_url, _VERSIONS)) == before


def test_loans_to_deposits_v1_hash_omits_default_input_addressing(
    migrated_database_url: str,
) -> None:
    """Default institution_code and period_offset_months leave loans_to_deposits v1 unchanged."""
    bundle = _bundle()
    loans_to_deposits = next(
        item for item in bundle.metrics.metrics if item.code == "loans_to_deposits"
    )
    pre_pr32_snapshot: dict[str, object] = {
        "code": "loans_to_deposits",
        "definition_version": 1,
        "label": "Loans to deposits",
        "lifecycle": "active",
        "implementation_key": "loans_to_deposits",
        "inputs": [
            {
                "role": "numerator",
                "canonical_concept_code": "gross_loans",
                "reporting_scope_code": "individual_legal_entity",
            },
            {
                "role": "denominator",
                "canonical_concept_code": "traditional_deposits",
                "reporting_scope_code": "individual_legal_entity",
            },
        ],
        "reporting_scope_rule": "exact",
        "output": {
            "unit_code": "ratio",
            "display_format": "percent",
            "display_decimal_places": 2,
        },
        "frequency": "monthly",
        "rounding": {
            "mode": "ROUND_HALF_EVEN",
            "calculation_decimal_places": 18,
        },
        "methodology_description": (
            "Divide gross loans by traditional deposits for the same entity, "
            "period, scope, currency, and compatible units."
        ),
    }
    expected_hash = "820275502f119ff02d71f2669d76fd09ede3d8060a27ad47c4c27618bfd46a37"
    assert definition_hash(pre_pr32_snapshot) == expected_hash
    assert metric_definition_hash(loans_to_deposits) == expected_hash

    _publish(migrated_database_url, bundle)
    stored = _rows(
        migrated_database_url,
        "select d.metric_code, v.definition_snapshot, v.definition_hash "
        "from metrics.metric_definition_versions v "
        "join metrics.metric_definitions d using (metric_definition_id) "
        "where d.metric_code in ('loans_to_deposits', 'loans_market_share') "
        "order by 1",
    )
    by_code = {code: (snapshot, digest) for code, snapshot, digest in stored}
    assert by_code["loans_to_deposits"] == (pre_pr32_snapshot, expected_hash)
    share_inputs = by_code["loans_market_share"][0]["inputs"]
    assert share_inputs == [
        {
            "role": "numerator",
            "canonical_concept_code": "gross_loans",
            "reporting_scope_code": "individual_legal_entity",
        },
        {
            "role": "denominator",
            "canonical_concept_code": "gross_loans",
            "reporting_scope_code": "individual_legal_entity",
            "institution_code": "banca_multiple_total",
        },
    ]

    offset_variant = loans_to_deposits.model_copy(
        update={
            "inputs": (
                loans_to_deposits.inputs[0],
                loans_to_deposits.inputs[1].model_copy(update={"period_offset_months": 12}),
            )
        }
    )
    assert metric_definition_hash(offset_variant) != expected_hash


@pytest.mark.parametrize(
    "statement",
    [
        "insert into evidence.regulators (regulator_code, name, country) "
        "values ('cnbv', 'Other name', 'MX')",
        "insert into registry.measurement_units (unit_code, dimension, currency_code, multiplier) "
        "values ('MXN', 'currency', 'MXN', 1000)",
    ],
)
def test_conflicting_constants_publish_nothing(
    migrated_database_url: str, statement: LiteralString
) -> None:
    with psycopg.connect(migrated_database_url) as connection:
        connection.execute(statement)
    before = _counts(migrated_database_url)

    with pytest.raises(DefinitionPublishError, match="different attributes"):
        _publish(migrated_database_url, _bundle())
    assert _counts(migrated_database_url) == before


def _reword_scope(documents: Documents) -> None:
    documents["reporting_scopes"]["reporting_scopes"][0]["definition"] = "Other text."


def _drop_institution(documents: Documents) -> None:
    documents["institutions"]["institutions"] = documents["institutions"]["institutions"][1:]


def _drop_mapping(documents: Documents) -> None:
    documents["mappings"]["mappings"] = documents["mappings"]["mappings"][1:]


def _downgrade_source(documents: Documents) -> None:
    _editable(documents["sources"]["sources"], "cnbv_portfolio")["definition_version"] = 1


def _bump_canonical(documents: Documents) -> None:
    _editable(documents["concepts"]["concepts"], "gross_loans")["definition_version"] = 2


def _change_data_nature(documents: Documents) -> None:
    concept = _editable(documents["concepts"]["concepts"], "gross_loans")
    concept["definition_version"] = 2
    concept["data_nature"] = "flow_ytd"
    concept["period_kind"] = "duration"


def _change_registration(documents: Documents) -> None:
    institution = _editable(documents["institutions"]["institutions"], "banorte")
    institution["definition_version"] = 2
    institution["registrations"][0]["valid_from"] = institution["aliases"][0]["valid_from"]


def _change_metric(documents: Documents) -> None:
    documents["metrics"]["metrics"][0]["methodology_description"] = "Another method."


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (_reword_scope, "published with other content"),
        (_drop_institution, "institution missing from YAML: bbva_mexico"),
        (_drop_mapping, "mapping missing from YAML"),
        (_downgrade_source, "version 2 is published"),
        (_bump_canonical, "mapping .*published with other content"),
        (_change_data_nature, "different attributes"),
        (_change_metric, "metric loans_to_deposits version 1 is published with other content"),
        (_change_registration, "registrations change or drop a published row"),
    ],
)
def test_conflicting_yaml_publishes_nothing(
    migrated_database_url: str, edit: Callable[[Documents], None], message: str
) -> None:
    _publish(migrated_database_url, _bundle())
    before = _counts(migrated_database_url)

    with pytest.raises(DefinitionPublishError, match=message):
        _publish(migrated_database_url, _bundle(edit), SHA_2)

    assert _counts(migrated_database_url) == before


def test_new_canonical_version_needs_and_accepts_a_new_mapping_pin(
    migrated_database_url: str,
) -> None:
    def edit(documents: Documents) -> None:
        _bump_canonical(documents)
        for mapping in documents["mappings"]["mappings"]:
            if mapping["canonical_concept_code"] == "gross_loans":
                mapping["definition_version"] += 1

    current = next(
        item.definition_version
        for item in _bundle().mappings.mappings
        if item.canonical_concept_code == "gross_loans"
    )
    _publish(migrated_database_url, _bundle())

    assert _publish(migrated_database_url, _bundle(edit), SHA_2) == PublishReport(2, 37)
    assert _rows(
        migrated_database_url,
        "select mv.definition_version, cv.definition_version "
        "from semantic.concept_mapping_versions mv "
        "join semantic.canonical_concept_versions cv using (canonical_concept_version_id) "
        "join semantic.canonical_concepts c on c.canonical_concept_id = cv.canonical_concept_id "
        "where c.concept_code = 'gross_loans' order by 1",
    ) == [(current, 1), (current + 1, 2)]


def test_new_institution_version_keeps_its_registration(migrated_database_url: str) -> None:
    def edit(documents: Documents) -> None:
        institution = _editable(documents["institutions"]["institutions"], "banorte")
        institution["definition_version"] = 2
        institution["canonical_label"] = "Banorte"

    _publish(migrated_database_url, _bundle())
    before = _counts(migrated_database_url)

    assert _publish(migrated_database_url, _bundle(edit), SHA_2) == PublishReport(1, 38)
    after = _counts(migrated_database_url)
    assert after.pop("registry.institution_definition_versions") == 6
    assert before.pop("registry.institution_definition_versions") == 5
    assert after == before


def test_runtime_role_cannot_publish(migrated_database_url: str) -> None:
    with psycopg.connect(migrated_database_url) as connection:
        connection.execute("set role service_role")
        connection.commit()
        with pytest.raises(DefinitionPublishError, match="nothing was published"):
            publish_definitions(connection, _bundle(), git_sha=SHA_1)
        # Committing here would keep any row that the publisher failed to roll back itself.
        connection.commit()

    assert set(_counts(migrated_database_url).values()) == {0}


def test_publishing_refuses_an_open_transaction(migrated_database_url: str) -> None:
    with psycopg.connect(migrated_database_url) as connection:
        connection.execute("select 1")
        with pytest.raises(DefinitionPublishError, match="without an open transaction"):
            publish_definitions(connection, _bundle(), git_sha=SHA_1)
