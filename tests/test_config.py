from __future__ import annotations

from copy import deepcopy
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.config import (
    ConfigValidationError,
    load_config_bundle,
    normalize_institution_alias,
)
from mx_bank_monitor.config.models import (
    Comparability,
    DriverMethod,
    LargestChangeAlertDefinition,
    MissingValueAlertDefinition,
    PercentileExtremeAlertDefinition,
    PercentileMethod,
    RankingOrder,
    RankingTieMethod,
    analytics_definition_hash,
    percentile_definition_hash,
)

runner = CliRunner()


def _valid_documents() -> dict[str, dict[str, Any]]:
    scope = "individual_legal_entity"
    return {
        "sources.yml": {
            "schema_version": 2,
            "sources": [
                {
                    "code": "test_source",
                    "definition_version": 1,
                    "label": "Test source",
                    "regulator_code": "cnbv",
                    "country": "MX",
                    "sector": "banca_multiple",
                    "adapter_key": "test_source",
                    "methodological_role": "primary",
                    "formats": ["csv"],
                    "endpoints": [
                        {"kind": "landing_page", "url": "https://example.test/source"}
                    ],
                    "reporting_scope_codes": [scope],
                    "lifecycle": "draft",
                }
            ],
        },
        "institutions.yml": {
            "schema_version": 2,
            "cohorts": [
                {
                    "code": "traditional_bank",
                    "label": "Traditional bank",
                    "definition": "Test editorial cohort.",
                    "lifecycle": "active",
                }
            ],
            "institutions": [],
        },
        "reporting_scopes.yml": {
            "schema_version": 2,
            "reporting_scopes": [
                {
                    "code": scope,
                    "definition_version": 1,
                    "label": "Individual legal entity",
                    "definition": "One regulated legal entity.",
                    "rationale": "Approved test scope.",
                    "lifecycle": "active",
                }
            ],
        },
        "concepts.yml": {
            "schema_version": 2,
            "concepts": [
                {
                    "code": "gross_loans",
                    "definition_version": 1,
                    "label": "Gross loans",
                    "definition": "Gross loan stock.",
                    "data_nature": "stock",
                    "period_kind": "instant",
                    "canonical_unit_code": "MXN",
                    "reporting_scope_codes": [scope],
                    "lifecycle": "active",
                },
                {
                    "code": "traditional_deposits",
                    "definition_version": 1,
                    "label": "Traditional deposits",
                    "definition": "Deposit stock.",
                    "data_nature": "stock",
                    "period_kind": "instant",
                    "canonical_unit_code": "MXN",
                    "reporting_scope_codes": [scope],
                    "lifecycle": "active",
                },
            ],
        },
        "mappings.yml": {
            "schema_version": 2,
            "regulatory_concepts": [],
            "mappings": [],
        },
        "metrics.yml": {
            "schema_version": 2,
            "metrics": [
                {
                    "code": "loans_to_deposits",
                    "definition_version": 1,
                    "label": "Loans to deposits",
                    "lifecycle": "draft",
                    "implementation_key": "loans_to_deposits",
                    "inputs": [
                        {
                            "role": "numerator",
                            "canonical_concept_code": "gross_loans",
                            "reporting_scope_code": scope,
                        },
                        {
                            "role": "denominator",
                            "canonical_concept_code": "traditional_deposits",
                            "reporting_scope_code": scope,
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
                    "methodology_description": "Descriptive text only.",
                }
            ],
        },
        "analytics.yml": {
            "schema_version": 2,
            "percentiles": [],
            "rankings": [],
            "drivers": [],
            "alerts": [],
            "minimum_amounts": [],
        },
        "saver_alerts.yml": {
            "schema_version": 2,
            "rules": [],
        },
    }


def _write_bundle(root: Path, documents: dict[str, dict[str, Any]]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for filename, document in documents.items():
        (root / filename).write_text(
            yaml.safe_dump(document, sort_keys=False), encoding="utf-8"
        )


def _mapping() -> dict[str, Any]:
    return {
        "source_code": "test_source",
        "regulatory_concept_code": "source_gross_loans",
        "regulatory_concept_definition_version": 1,
        "canonical_concept_code": "gross_loans",
        "reporting_scope_code": "individual_legal_entity",
        "definition_version": 1,
        "transformation_key": None,
        "comparability": "EXACT",
        "lifecycle": "draft",
        "methodology_notes": "Direct source-to-canonical mapping.",
        "provenance": "Synthetic test evidence.",
        "valid_from": date(2024, 1, 1),
        "valid_to": None,
    }


def _add_regulatory_concept(documents: dict[str, dict[str, Any]]) -> None:
    documents["mappings.yml"]["regulatory_concepts"] = [
        {
            "source_code": "test_source",
            "code": "source_gross_loans",
            "definition_version": 1,
            "label": "Source gross loans",
            "definition": "Synthetic source taxonomy concept.",
            "reporting_scope_codes": ["individual_legal_entity"],
            "lifecycle": "draft",
            "valid_from": date(2024, 1, 1),
            "valid_to": None,
        }
    ]


def _institution(
    code: str,
    label: str,
    *,
    source_code: str = "test_source",
    registration_code: str = "REG-1",
    alias_value: str = "Shared Bank",
    valid_from: date = date(2024, 1, 1),
    valid_to: date | None = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "definition_version": 1,
        "canonical_label": label,
        "country": "MX",
        "lifecycle": "draft",
        "provenance": "Synthetic test evidence.",
        "registrations": [
            {
                "regulator_code": "cnbv",
                "registration_type": "test_registration",
                "registration_code": registration_code,
                "source_code": source_code,
                "valid_from": valid_from,
                "valid_to": valid_to,
            }
        ],
        "aliases": [
            {
                "value": alias_value,
                "alias_type": "source_label",
                "source_code": source_code,
                "valid_from": valid_from,
                "valid_to": valid_to,
            }
        ],
        "cohorts": [],
    }


FIRST_REVIEWED_CODES = (
    "bbva_mexico",
    "banorte",
    "banco_azteca",
    "banregio",
    "banca_multiple_total",
)


def test_repository_config_bundle_is_valid_and_deterministic() -> None:
    repository_root = Path(__file__).resolve().parents[1]

    first = load_config_bundle(repository_root / "config")
    second = load_config_bundle(repository_root / "config")

    assert first.model_dump(mode="json") == second.model_dump(mode="json")
    assert len(first.sources.sources) == 3
    registrations = {
        item.code: (item.registrations[0].registration_code, item.registrations[0].valid_from)
        for item in first.institutions.institutions
    }
    # The dates of the other banks are checked against the reader in test_all_banks_window.py.
    assert len(registrations) == 57
    assert registrations["nubank"] == ("040638", date(2026, 8, 1))
    assert {code: registrations[code] for code in FIRST_REVIEWED_CODES} == {
        "bbva_mexico": ("040012", date(2000, 12, 1)),
        "banorte": ("040072", date(2000, 12, 1)),
        "banco_azteca": ("040127", date(2002, 10, 1)),
        "banregio": ("040058", date(2000, 12, 1)),
        "banca_multiple_total": ("5", date(2000, 12, 1)),
    }
    total = next(
        item for item in first.institutions.institutions if item.code == "banca_multiple_total"
    )
    assert total.registrations[0].registration_type == "cnbv_aggregate_code"
    assert total.cohorts == ()
    assert [scope.code for scope in first.reporting_scopes.reporting_scopes] == [
        "individual_legal_entity",
        "bank_with_sofom_er",
    ]
    assert [concept.code for concept in first.concepts.concepts] == [
        "gross_loans",
        "traditional_deposits",
        "net_income_ytd",
        "loans_stages_1_2",
        "loans_stage_3",
        "total_assets",
        "shareholders_equity",
    ]
    assert {
        item.regulatory_concept_code: (item.canonical_concept_code, item.reporting_scope_code)
        for item in first.mappings.mappings
    } == {
        "40100185": ("gross_loans", "individual_legal_entity"),
        "40100085": ("traditional_deposits", "individual_legal_entity"),
        "40100013": ("net_income_ytd", "individual_legal_entity"),
        "40100224": ("loans_stages_1_2", "individual_legal_entity"),
        "40100341": ("loans_stage_3", "individual_legal_entity"),
        "40100001": ("total_assets", "individual_legal_entity"),
        "40100002": ("shareholders_equity", "individual_legal_entity"),
    }
    assert [metric.code for metric in first.metrics.metrics] == [
        "loans_to_deposits",
        "loans_market_share",
        "deposits_market_share",
        "loans_yoy_growth",
        "deposits_yoy_growth",
        "delinquency_ratio",
        "return_on_assets",
        "return_on_equity",
    ]
    assert len(first.analytics.percentiles) == 1
    percentile = first.analytics.percentiles[0]
    assert percentile.code == "historical_percentile"
    assert percentile.definition_version == 1
    assert percentile.lifecycle.value == "active"
    assert percentile.window_months == 36
    assert percentile.minimum_observations == 13
    assert percentile.comparability == (Comparability.EXACT,)
    assert percentile.method is PercentileMethod.MID_RANK
    assert percentile.metric_codes == (
        "loans_to_deposits",
        "loans_market_share",
        "deposits_market_share",
        "loans_yoy_growth",
        "deposits_yoy_growth",
    )
    assert len(first.analytics.rankings) == 1
    ranking = first.analytics.rankings[0]
    assert ranking.code == "comparable_bank_ranking"
    assert ranking.definition_version == 1
    assert ranking.lifecycle.value == "active"
    assert ranking.comparability == (Comparability.EXACT,)
    assert ranking.order is RankingOrder.DESCENDING
    assert ranking.tie_method is RankingTieMethod.COMPETITION
    assert ranking.minimum_banks == 2
    assert ranking.metric_codes == (
        "loans_to_deposits",
        "loans_market_share",
        "deposits_market_share",
        "loans_yoy_growth",
        "deposits_yoy_growth",
    )
    assert len(first.analytics.drivers) == 1
    driver = first.analytics.drivers[0]
    assert driver.code == "ratio_input_effects"
    assert driver.definition_version == 1
    assert driver.lifecycle.value == "active"
    assert driver.method is DriverMethod.MIDPOINT
    assert driver.comparability == (Comparability.EXACT,)
    assert [
        (spec.metric_code, spec.numerator_role, spec.denominator_role, spec.constant_offset)
        for spec in driver.metrics
    ] == [
        ("loans_to_deposits", "numerator", "denominator", 0),
        ("loans_market_share", "numerator", "denominator", 0),
        ("deposits_market_share", "numerator", "denominator", 0),
        ("loans_yoy_growth", "current", "base", -1),
        ("deposits_yoy_growth", "current", "base", -1),
    ]
    assert [item.code for item in first.analytics.alerts] == [
        "historical_extreme",
        "largest_monthly_change",
        "missing_value",
    ]
    hist_alert, change_alert, missing_alert = first.analytics.alerts
    assert isinstance(hist_alert, PercentileExtremeAlertDefinition)
    assert (hist_alert.percentile_code, hist_alert.percentile_definition_version) == (
        "historical_percentile",
        1,
    )
    assert (hist_alert.low, hist_alert.high) == (5, 95)
    assert hist_alert.metric_codes == (
        "loans_to_deposits",
        "loans_yoy_growth",
        "deposits_yoy_growth",
    )
    assert isinstance(change_alert, LargestChangeAlertDefinition)
    assert (change_alert.window_months, change_alert.minimum_changes) == (36, 12)
    assert change_alert.metric_codes == (
        "loans_to_deposits",
        "loans_market_share",
        "deposits_market_share",
    )
    assert isinstance(missing_alert, MissingValueAlertDefinition)
    assert missing_alert.metric_codes == (
        "loans_to_deposits",
        "loans_market_share",
        "deposits_market_share",
        "loans_yoy_growth",
        "deposits_yoy_growth",
    )
    assert len(first.analytics.minimum_amounts) == 1
    minimum = first.analytics.minimum_amounts[0]
    assert minimum.code == "minimum_ratio_base"
    assert minimum.definition_version == 2
    assert minimum.lifecycle.value == "active"
    assert minimum.minimum_amount == Decimal("250000000")
    assert minimum.unit_code == "MXN"
    balance_roles = tuple(f"balance_m{index:02d}" for index in range(12))
    assert [
        (spec.metric_code, spec.base_roles, spec.base_divisor) for spec in minimum.metrics
    ] == [
        ("loans_to_deposits", ("denominator",), 1),
        ("delinquency_ratio", ("stage_3", "stages_1_2"), 1),
        ("loans_yoy_growth", ("base",), 1),
        ("deposits_yoy_growth", ("base",), 1),
        ("return_on_assets", balance_roles, 12),
        ("return_on_equity", balance_roles, 12),
    ]
    assert "formula:" not in (repository_root / "config" / "metrics.yml").read_text(
        encoding="utf-8"
    )


def test_valid_minimal_zero_institution_bundle(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, _valid_documents())

    bundle = load_config_bundle(config_dir)

    assert bundle.institutions.institutions == ()
    assert bundle.mappings.mappings == ()


def test_duplicate_yaml_mapping_key_is_rejected(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, _valid_documents())
    (config_dir / "sources.yml").write_text(
        "schema_version: 2\nschema_version: 2\nsources: []\n", encoding="utf-8"
    )

    with pytest.raises(ConfigValidationError, match="duplicate key 'schema_version'"):
        load_config_bundle(config_dir)


def test_unsupported_schema_version_is_rejected(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["concepts.yml"]["schema_version"] = 1
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="unsupported schema_version 1; expected 2"):
        load_config_bundle(config_dir)


def test_missing_required_file_is_rejected(tmp_path: Path) -> None:
    documents = _valid_documents()
    del documents["reporting_scopes.yml"]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="missing required configuration file"):
        load_config_bundle(config_dir)


def test_extra_unknown_field_is_rejected(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["sources.yml"]["sources"][0]["secret_token"] = "must-not-be-accepted"
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="Extra inputs are not permitted") as error:
        load_config_bundle(config_dir)
    assert "must-not-be-accepted" not in str(error.value)


def test_executable_formula_field_is_not_part_of_metric_contract(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["metrics.yml"]["metrics"][0]["formula"] = "dangerous_expression()"
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="Extra inputs are not permitted") as error:
        load_config_bundle(config_dir)
    assert "dangerous_expression" not in str(error.value)


def test_malformed_yaml_is_rejected(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, _valid_documents())
    (config_dir / "metrics.yml").write_text("metrics: [\n", encoding="utf-8")

    with pytest.raises(ConfigValidationError, match="invalid YAML"):
        load_config_bundle(config_dir)


def test_duplicate_source_code_is_rejected(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["sources.yml"]["sources"].append(
        deepcopy(documents["sources.yml"]["sources"][0])
    )
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="duplicate source code: test_source"):
        load_config_bundle(config_dir)


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("methodological_role", "unknown_role"),
        ("formats", ["json"]),
    ],
)
def test_invalid_source_vocabularies_are_rejected(
    tmp_path: Path, field: str, invalid_value: object
) -> None:
    documents = _valid_documents()
    documents["sources.yml"]["sources"][0][field] = invalid_value
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="Input should be"):
        load_config_bundle(config_dir)


@pytest.mark.parametrize(
    ("field", "value"),
    [("regulator_code", "other_regulator"), ("country", "US"), ("sector", "sofipo")],
)
def test_source_product_boundary_is_explicit(
    tmp_path: Path, field: str, value: str
) -> None:
    documents = _valid_documents()
    documents["sources.yml"]["sources"][0][field] = value
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(
        ConfigValidationError, match="outside the Mexico/banca multiple v1 boundary"
    ):
        load_config_bundle(config_dir)


def _artifact_endpoint(role: str, artifact_format: str) -> dict[str, str]:
    return {
        "kind": "artifact",
        "url": f"https://example.test/artifacts/{role}.{artifact_format}",
        "artifact_role": role,
        "artifact_format": artifact_format,
    }


def _documents_with_artifacts(*endpoints: dict[str, str]) -> dict[str, dict[str, Any]]:
    documents = _valid_documents()
    source = documents["sources.yml"]["sources"][0]
    source["formats"] = ["csv", "zip"]
    source["endpoints"].extend(endpoints)
    return documents


def test_zip_artifact_endpoints_are_accepted(tmp_path: Path) -> None:
    documents = _documents_with_artifacts(
        _artifact_endpoint("data_archive", "zip"), _artifact_endpoint("catalog", "csv")
    )
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    source = load_config_bundle(config_dir).sources.sources[0]

    assert [item.value for item in source.formats] == ["csv", "zip"]
    assert [
        (item.kind.value, item.artifact_role, getattr(item.artifact_format, "value", None))
        for item in source.endpoints
    ] == [
        ("landing_page", None, None),
        ("artifact", "data_archive", "zip"),
        ("artifact", "catalog", "csv"),
    ]


@pytest.mark.parametrize("missing", ["artifact_role", "artifact_format"])
def test_artifact_endpoint_requires_role_and_format(tmp_path: Path, missing: str) -> None:
    endpoint = _artifact_endpoint("data_archive", "zip")
    del endpoint[missing]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, _documents_with_artifacts(endpoint))

    with pytest.raises(ConfigValidationError, match=f"artifact endpoint requires {missing}"):
        load_config_bundle(config_dir)


@pytest.mark.parametrize(
    ("kind", "field", "value"),
    [
        ("landing_page", "artifact_role", "data_archive"),
        ("landing_page", "artifact_format", "zip"),
        ("document_library", "artifact_role", "data_archive"),
        ("document_library", "artifact_format", "csv"),
    ],
)
def test_non_artifact_endpoint_rejects_artifact_fields(
    tmp_path: Path, kind: str, field: str, value: str
) -> None:
    documents = _documents_with_artifacts()
    documents["sources.yml"]["sources"][0]["endpoints"] = [
        {"kind": kind, "url": "https://example.test/source", field: value}
    ]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(
        ConfigValidationError,
        match=f"{kind} endpoint must not declare artifact_role or artifact_format",
    ):
        load_config_bundle(config_dir)


@pytest.mark.parametrize("kind", ["landing_page", "document_library"])
def test_non_artifact_endpoint_with_omitted_artifact_fields_is_accepted(
    tmp_path: Path, kind: str
) -> None:
    documents = _valid_documents()
    documents["sources.yml"]["sources"][0]["endpoints"] = [
        {"kind": kind, "url": "https://example.test/source"}
    ]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    endpoint = load_config_bundle(config_dir).sources.sources[0].endpoints[0]

    assert (endpoint.artifact_role, endpoint.artifact_format) == (None, None)


@pytest.mark.parametrize("kind", ["landing_page", "document_library"])
@pytest.mark.parametrize(
    "explicit_nulls",
    [
        {"artifact_role": None},
        {"artifact_format": None},
        {"artifact_role": None, "artifact_format": None},
    ],
)
def test_non_artifact_endpoint_rejects_explicit_null_artifact_fields(
    tmp_path: Path, kind: str, explicit_nulls: dict[str, None]
) -> None:
    documents = _valid_documents()
    documents["sources.yml"]["sources"][0]["endpoints"] = [
        {"kind": kind, "url": "https://example.test/source", **explicit_nulls}
    ]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)
    assert ": null" in (config_dir / "sources.yml").read_text(encoding="utf-8")

    with pytest.raises(
        ConfigValidationError,
        match=f"{kind} endpoint must not declare artifact_role or artifact_format",
    ):
        load_config_bundle(config_dir)


@pytest.mark.parametrize("explicit_null", ["artifact_role", "artifact_format"])
def test_artifact_endpoint_rejects_explicit_null_role_or_format(
    tmp_path: Path, explicit_null: str
) -> None:
    endpoint: dict[str, str | None] = {**_artifact_endpoint("data_archive", "zip")}
    endpoint[explicit_null] = None
    documents = _documents_with_artifacts()
    documents["sources.yml"]["sources"][0]["endpoints"].append(endpoint)
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(
        ConfigValidationError, match=f"artifact endpoint requires {explicit_null}"
    ):
        load_config_bundle(config_dir)


def test_artifact_format_must_be_declared_by_source(tmp_path: Path) -> None:
    documents = _documents_with_artifacts(_artifact_endpoint("data_archive", "zip"))
    documents["sources.yml"]["sources"][0]["formats"] = ["csv"]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(
        ConfigValidationError,
        match="artifact role data_archive format zip is not declared in source formats",
    ):
        load_config_bundle(config_dir)


def test_duplicate_artifact_roles_are_rejected(tmp_path: Path) -> None:
    second = _artifact_endpoint("catalog", "csv")
    second["url"] = "https://example.test/artifacts/other-catalog.csv"
    documents = _documents_with_artifacts(_artifact_endpoint("catalog", "csv"), second)
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="duplicate artifact role: catalog"):
        load_config_bundle(config_dir)


def test_duplicate_artifact_endpoint_url_is_still_rejected(tmp_path: Path) -> None:
    second = _artifact_endpoint("catalog", "csv")
    second["artifact_role"] = "other_catalog"
    documents = _documents_with_artifacts(_artifact_endpoint("catalog", "csv"), second)
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="duplicate source endpoint: artifact:"):
        load_config_bundle(config_dir)


def test_repository_cnbv_portfolio_artifact_contract() -> None:
    repository_root = Path(__file__).resolve().parents[1]
    sources = {
        source.code: source
        for source in load_config_bundle(repository_root / "config").sources.sources
    }
    portfolio = sources["cnbv_portfolio"]
    official_base = (
        "https://portafolioinfdoctos.cnbv.gob.mx/Documentacion/minfo/CSV/series_historicas/BM/"
    )

    assert portfolio.definition_version == 2
    assert portfolio.adapter_key == "cnbv_portfolio"
    assert portfolio.methodological_role.value == "primary"
    assert portfolio.reporting_scope_codes == (
        "individual_legal_entity",
        "bank_with_sofom_er",
    )
    assert portfolio.lifecycle.value == "active"
    assert [item.value for item in portfolio.formats] == ["csv", "zip"]
    assert "xlsx" not in {item.value for item in portfolio.formats}
    assert [
        (item.kind.value, str(item.url)) for item in portfolio.endpoints if item.kind != "artifact"
    ] == [("landing_page", "https://portafolioinfo.cnbv.gob.mx/Paginas/Inicio.aspx")]
    assert {
        item.artifact_role: (getattr(item.artifact_format, "value", None), str(item.url))
        for item in portfolio.endpoints
        if item.kind == "artifact"
    } == {
        "historical_series_data": ("zip", official_base + "sh_datos_csv_40.zip"),
        "concept_catalog": ("csv", official_base + "cat_conceptos_40.csv"),
        "institution_catalog": ("csv", official_base + "cat_instituciones_40.csv"),
    }
    assert len([item for item in portfolio.endpoints if item.kind == "artifact"]) == 3

    assert [item.value for item in sources["cnbv_bulletin"].formats] == ["xlsx"]
    assert [item.value for item in sources["cnbv_capital"].formats] == ["pdf"]
    for code in ("cnbv_bulletin", "cnbv_capital"):
        assert [item.kind.value for item in sources[code].endpoints] == ["document_library"]
        assert sources[code].lifecycle.value == "draft"


def test_invalid_institution_validity_and_unknown_cohort_are_rejected(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["institutions.yml"]["institutions"] = [
        {
            "code": "test_bank",
            "definition_version": 1,
            "canonical_label": "Test Bank",
            "country": "MX",
            "lifecycle": "draft",
            "provenance": "Synthetic test evidence.",
            "registrations": [],
            "aliases": [],
            "cohorts": [
                {
                    "cohort_code": "unknown_cohort",
                    "rationale": "Synthetic test.",
                    "valid_from": date(2025, 1, 2),
                    "valid_to": date(2025, 1, 1),
                }
            ],
        }
    ]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="valid_from must be on or before valid_to"):
        load_config_bundle(config_dir)

    documents["institutions.yml"]["institutions"][0]["cohorts"][0]["valid_to"] = None
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="references unknown cohort unknown_cohort"):
        load_config_bundle(config_dir)


def test_ambiguous_alias_and_registration_identity_are_rejected(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["institutions.yml"]["institutions"] = [
        _institution("bank_one", "Bank One"),
        _institution("bank_two", "Bank Two"),
    ]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(
        ConfigValidationError, match="duplicate overlapping regulatory registration"
    ):
        load_config_bundle(config_dir)

    documents["institutions.yml"]["institutions"][1]["registrations"] = []
    with pytest.raises(ConfigValidationError, match="ambiguous overlapping alias"):
        _write_bundle(config_dir, documents)
        load_config_bundle(config_dir)


def test_alias_identity_is_source_specific_and_different_aliases_can_coexist(
    tmp_path: Path,
) -> None:
    documents = _valid_documents()
    second_source = deepcopy(documents["sources.yml"]["sources"][0])
    second_source["code"] = "second_source"
    documents["sources.yml"]["sources"].append(second_source)

    bank_one = _institution("bank_one", "Bank One")
    bank_one["aliases"].append(
        {
            "value": "Another Bank One Alias",
            "alias_type": "trade_name",
            "source_code": "test_source",
            "valid_from": date(2024, 1, 1),
            "valid_to": None,
        }
    )
    bank_two = _institution(
        "bank_two",
        "Bank Two",
        source_code="second_source",
        registration_code="REG-2",
    )
    documents["institutions.yml"]["institutions"] = [bank_one, bank_two]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    bundle = load_config_bundle(config_dir)

    assert [source.adapter_key for source in bundle.sources.sources] == [
        "test_source",
        "test_source",
    ]
    assert len(bundle.institutions.institutions[0].aliases) == 2

    bank_two["aliases"][0]["source_code"] = "test_source"
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="ambiguous overlapping alias"):
        load_config_bundle(config_dir)


def test_inclusive_validity_boundaries_are_deterministic(tmp_path: Path) -> None:
    documents = _valid_documents()
    first = _institution(
        "bank_one", "Bank One", valid_to=date(2026, 5, 31)
    )
    second = _institution(
        "bank_two", "Bank Two", valid_from=date(2026, 6, 1)
    )
    first["aliases"] = []
    second["aliases"] = []
    documents["institutions.yml"]["institutions"] = [first, second]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    load_config_bundle(config_dir)

    first["registrations"][0]["valid_to"] = date(2026, 6, 1)
    _write_bundle(config_dir, documents)
    with pytest.raises(
        ConfigValidationError, match="duplicate overlapping regulatory registration"
    ):
        load_config_bundle(config_dir)


def test_normalize_institution_alias_matches_casefold_contract() -> None:
    raw_alias = "Banco Uno"
    assert normalize_institution_alias("  Banco   Uno  ") == "banco uno"
    assert normalize_institution_alias(raw_alias) == " ".join(raw_alias.split()).casefold()
    assert normalize_institution_alias("BANCO\tUNO") == "banco uno"


def test_institution_definition_requires_definition_version(tmp_path: Path) -> None:
    documents = _valid_documents()
    institution = _institution("bank_one", "Bank One")
    del institution["definition_version"]
    documents["institutions.yml"]["institutions"] = [institution]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="definition_version"):
        load_config_bundle(config_dir)


def test_overlapping_same_cohort_membership_is_rejected(tmp_path: Path) -> None:
    documents = _valid_documents()
    institution = _institution("bank_one", "Bank One")
    institution["cohorts"] = [
        {
            "cohort_code": "traditional_bank",
            "rationale": "First membership.",
            "valid_from": date(2024, 1, 1),
            "valid_to": None,
        },
        {
            "cohort_code": "traditional_bank",
            "rationale": "Overlapping membership.",
            "valid_from": date(2025, 1, 1),
            "valid_to": None,
        },
    ]
    documents["institutions.yml"]["institutions"] = [institution]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(
        ConfigValidationError, match="overlapping cohort membership traditional_bank"
    ):
        load_config_bundle(config_dir)


def test_different_cohort_memberships_may_overlap(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["institutions.yml"]["cohorts"].append(
        {
            "code": "digital_bank",
            "label": "Digital bank",
            "definition": "Second test cohort.",
            "lifecycle": "active",
        }
    )
    institution = _institution("bank_one", "Bank One")
    institution["cohorts"] = [
        {
            "cohort_code": "traditional_bank",
            "rationale": "Traditional membership.",
            "valid_from": date(2024, 1, 1),
            "valid_to": None,
        },
        {
            "cohort_code": "digital_bank",
            "rationale": "Digital membership.",
            "valid_from": date(2024, 1, 1),
            "valid_to": None,
        },
    ]
    documents["institutions.yml"]["institutions"] = [institution]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    bundle = load_config_bundle(config_dir)

    assert [item.cohort_code for item in bundle.institutions.institutions[0].cohorts] == [
        "traditional_bank",
        "digital_bank",
    ]


@pytest.mark.parametrize(
    ("target", "value", "message"),
    [
        ("source_code", "unknown_source", "references unknown source unknown_source"),
        (
            "canonical_concept_code",
            "unknown_concept",
            "references unknown canonical concept unknown_concept",
        ),
        (
            "reporting_scope_code",
            "unknown_scope",
            "references unknown reporting scope unknown_scope",
        ),
    ],
)
def test_mapping_unknown_references_are_rejected(
    tmp_path: Path, target: str, value: str, message: str
) -> None:
    documents = _valid_documents()
    _add_regulatory_concept(documents)
    mapping = _mapping()
    mapping[target] = value
    documents["mappings.yml"]["mappings"] = [mapping]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match=message):
        load_config_bundle(config_dir)


def test_mapping_unknown_regulatory_concept_is_rejected(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["mappings.yml"]["mappings"] = [_mapping()]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="unknown regulatory concept"):
        load_config_bundle(config_dir)


def test_mapping_source_scope_combination_must_be_declared(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["reporting_scopes.yml"]["reporting_scopes"].append(
        {
            "code": "synthetic_scope",
            "definition_version": 1,
            "label": "Synthetic scope",
            "definition": "A scope used only by isolated tests.",
            "rationale": "Synthetic test fixture.",
            "lifecycle": "draft",
        }
    )
    documents["concepts.yml"]["concepts"][0]["reporting_scope_codes"].append(
        "synthetic_scope"
    )
    _add_regulatory_concept(documents)
    documents["mappings.yml"]["regulatory_concepts"][0]["reporting_scope_codes"].append(
        "synthetic_scope"
    )
    mapping = _mapping()
    mapping["reporting_scope_code"] = "synthetic_scope"
    documents["mappings.yml"]["mappings"] = [mapping]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="unsupported by source test_source"):
        load_config_bundle(config_dir)


@pytest.mark.parametrize(
    ("field", "value"),
    [("comparability", "SIMILAR"), ("lifecycle", "published")],
)
def test_invalid_mapping_vocabularies_are_rejected(
    tmp_path: Path, field: str, value: str
) -> None:
    documents = _valid_documents()
    _add_regulatory_concept(documents)
    mapping = _mapping()
    mapping[field] = value
    documents["mappings.yml"]["mappings"] = [mapping]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="Input should be"):
        load_config_bundle(config_dir)


def test_duplicate_mapping_version_and_overlapping_active_ranges_are_rejected(
    tmp_path: Path,
) -> None:
    documents = _valid_documents()
    _add_regulatory_concept(documents)
    mapping = _mapping()
    documents["mappings.yml"]["mappings"] = [mapping, deepcopy(mapping)]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="duplicate mapping identity/version"):
        load_config_bundle(config_dir)

    mapping["lifecycle"] = "active"
    second = deepcopy(mapping)
    second["definition_version"] = 2
    second["valid_from"] = date(2025, 1, 1)
    documents["mappings.yml"]["mappings"] = [mapping, second]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="overlapping active mapping ranges"):
        load_config_bundle(config_dir)


def test_distinct_mapping_targets_may_share_ranges_and_transformation_keys(
    tmp_path: Path,
) -> None:
    documents = _valid_documents()
    _add_regulatory_concept(documents)
    first = _mapping()
    first["transformation_key"] = "identity"
    second = deepcopy(first)
    second["canonical_concept_code"] = "traditional_deposits"
    documents["mappings.yml"]["mappings"] = [first, second]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    bundle = load_config_bundle(config_dir)

    assert [mapping.transformation_key for mapping in bundle.mappings.mappings] == [
        "identity",
        "identity",
    ]

    for mapping in documents["mappings.yml"]["mappings"]:
        mapping["lifecycle"] = "active"
        mapping["transformation_key"] = None
    _write_bundle(config_dir, documents)
    load_config_bundle(config_dir)


def test_metric_unknown_input_and_malformed_implementation_key_are_rejected(
    tmp_path: Path,
) -> None:
    documents = _valid_documents()
    metric = documents["metrics.yml"]["metrics"][0]
    metric["inputs"][0]["canonical_concept_code"] = "unknown_concept"
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="unknown canonical concept unknown_concept"):
        load_config_bundle(config_dir)

    metric["inputs"][0]["canonical_concept_code"] = "gross_loans"
    metric["implementation_key"] = "not-a-valid-key"
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="String should match pattern"):
        load_config_bundle(config_dir)


def test_metric_versions_may_share_an_implementation_key(tmp_path: Path) -> None:
    documents = _valid_documents()
    second = deepcopy(documents["metrics.yml"]["metrics"][0])
    second["definition_version"] = 2
    documents["metrics.yml"]["metrics"].append(second)
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    bundle = load_config_bundle(config_dir)

    assert [metric.implementation_key for metric in bundle.metrics.metrics] == [
        "loans_to_deposits",
        "loans_to_deposits",
    ]

    second["definition_version"] = 1
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="duplicate metric identity/version"):
        load_config_bundle(config_dir)


def test_scope_is_required_and_never_defaulted(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["reporting_scopes.yml"]["reporting_scopes"] = []
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="reporting_scopes must not be empty"):
        load_config_bundle(config_dir)

    documents = _valid_documents()
    del documents["metrics.yml"]["metrics"][0]["inputs"][0]["reporting_scope_code"]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="Field required"):
        load_config_bundle(config_dir)


def test_exact_metric_scope_rule_rejects_mixed_input_scopes(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["metrics.yml"]["metrics"][0]["inputs"][0][
        "reporting_scope_code"
    ] = "synthetic_scope"
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="requires one shared input scope"):
        load_config_bundle(config_dir)


def test_active_metric_needs_a_registered_implementation(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["metrics.yml"]["metrics"][0]["lifecycle"] = "active"
    documents["metrics.yml"]["metrics"][0]["implementation_key"] = "not_registered"
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="has no registered implementation"):
        load_config_bundle(config_dir)


def test_active_metric_declares_the_roles_of_its_implementation(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["metrics.yml"]["metrics"][0]["lifecycle"] = "active"
    documents["metrics.yml"]["metrics"][0]["inputs"][0]["role"] = "loans"
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match="must declare exactly the input roles"):
        load_config_bundle(config_dir)


def test_active_mapping_transformation_is_rejected_until_python_registry_exists(
    tmp_path: Path,
) -> None:
    documents = _valid_documents()
    _add_regulatory_concept(documents)
    mapping = _mapping()
    mapping["lifecycle"] = "active"
    mapping["transformation_key"] = "normalize_source_value"
    documents["mappings.yml"]["mappings"] = [mapping]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(
        ConfigValidationError, match="before the executable transformation registry exists"
    ):
        load_config_bundle(config_dir)


def test_metric_input_addressing_fields_are_validated(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["institutions.yml"]["institutions"] = [
        _institution("system_total", "System Total", registration_code="5")
    ]
    metric_input = documents["metrics.yml"]["metrics"][0]["inputs"][1]
    metric_input["institution_code"] = "system_total"
    metric_input["period_offset_months"] = 12
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    bundle = load_config_bundle(config_dir)
    declared = bundle.metrics.metrics[0].inputs[1]
    assert declared.institution_code == "system_total"
    assert declared.period_offset_months == 12
    assert bundle.metrics.metrics[0].inputs[0].institution_code is None
    assert bundle.metrics.metrics[0].inputs[0].period_offset_months == 0

    metric_input["period_offset_months"] = 120
    _write_bundle(config_dir, documents)
    assert load_config_bundle(config_dir).metrics.metrics[0].inputs[1].period_offset_months == 120

    metric_input["institution_code"] = "unknown_total"
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="references unknown institution unknown_total"):
        load_config_bundle(config_dir)

    metric_input["institution_code"] = "Not-Valid"
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="String should match pattern"):
        load_config_bundle(config_dir)


@pytest.mark.parametrize("bad_offset", [-1, 121, True, "12", 1.5])
def test_metric_input_rejects_invalid_period_offset_months(
    tmp_path: Path, bad_offset: object
) -> None:
    documents = _valid_documents()
    documents["metrics.yml"]["metrics"][0]["inputs"][0]["period_offset_months"] = bad_offset
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError):
        load_config_bundle(config_dir)


def test_validate_config_cli_reports_success_and_clean_failure(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, _valid_documents())

    valid = runner.invoke(cli.app, ["validate-config", "--config-dir", str(config_dir)])
    assert valid.exit_code == 0
    assert "config valid: schema_version=2 sources=1 institutions=0" in valid.output
    assert "percentiles=0" in valid.output
    assert "rankings=0" in valid.output
    assert "drivers=0" in valid.output
    assert "alerts=0" in valid.output

    (config_dir / "concepts.yml").write_text("concepts: [\n", encoding="utf-8")
    invalid = runner.invoke(cli.app, ["validate-config", "--config-dir", str(config_dir)])
    assert invalid.exit_code == 1
    assert "config validation failed" in invalid.output
    assert "invalid YAML" in invalid.output
    assert "Traceback" not in invalid.output


def _percentile() -> dict[str, Any]:
    return {
        "code": "historical_percentile",
        "definition_version": 1,
        "label": "Historical percentile",
        "lifecycle": "active",
        "window_months": 36,
        "minimum_observations": 13,
        "comparability": ["EXACT"],
        "method": "mid_rank",
        "methodology_description": "Bank compared with its own trailing history.",
        "metric_codes": ["loans_to_deposits"],
    }


def _minimum_amount() -> dict[str, Any]:
    return {
        "code": "minimum_ratio_base",
        "definition_version": 1,
        "label": "Minimum ratio base",
        "lifecycle": "active",
        "minimum_amount": "250000000",
        "unit_code": "MXN",
        "methodology_description": "Hide a ratio when its base amount is too low.",
        "metrics": [
            {
                "metric_code": "loans_to_deposits",
                "base_roles": ["denominator"],
            }
        ],
    }


def test_analytics_minimum_amount_validation_and_hash(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    documents = _valid_documents()
    documents["analytics.yml"]["minimum_amounts"] = [_minimum_amount()]
    _write_bundle(config_dir, documents)

    bundle = load_config_bundle(config_dir)
    assert len(bundle.analytics.minimum_amounts) == 1
    minimum = bundle.analytics.minimum_amounts[0]
    assert minimum.minimum_amount == Decimal("250000000")
    assert minimum.metrics[0].base_divisor == 1
    assert len(analytics_definition_hash(minimum)) == 64

    # A base divisor is a strict positive integer.
    item = _minimum_amount()
    item["metrics"][0]["base_divisor"] = 12
    documents["analytics.yml"]["minimum_amounts"] = [item]
    _write_bundle(config_dir, documents)
    assert load_config_bundle(config_dir).analytics.minimum_amounts[0].metrics[0].base_divisor == 12

    for bad_divisor, match in (
        (0, "greater than or equal to 1"),
        (True, "valid integer"),
        ("12", "valid integer"),
        (1.5, "valid integer"),
    ):
        item = _minimum_amount()
        item["metrics"][0]["base_divisor"] = bad_divisor
        documents["analytics.yml"]["minimum_amounts"] = [item]
        _write_bundle(config_dir, documents)
        with pytest.raises(ConfigValidationError, match=match):
            load_config_bundle(config_dir)

    # Extra fields are rejected.
    extra = _minimum_amount()
    extra["extra_key"] = "forbidden"
    documents["analytics.yml"]["minimum_amounts"] = [extra]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="Extra inputs are not permitted"):
        load_config_bundle(config_dir)

    # The amount is exact positive decimal text, never a number or float.
    for bad_amount in ("0", "-1", "abc", "Infinity", 250000000, 250000000.0, True):
        item = _minimum_amount()
        item["minimum_amount"] = bad_amount
        documents["analytics.yml"]["minimum_amounts"] = [item]
        _write_bundle(config_dir, documents)
        with pytest.raises(ConfigValidationError):
            load_config_bundle(config_dir)

    # Empty roles, duplicate roles, empty metrics, and duplicate metric codes are rejected.
    item = _minimum_amount()
    item["metrics"][0]["base_roles"] = []
    documents["analytics.yml"]["minimum_amounts"] = [item]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="base_roles must not be empty"):
        load_config_bundle(config_dir)

    item = _minimum_amount()
    item["metrics"][0]["base_roles"] = ["denominator", "denominator"]
    documents["analytics.yml"]["minimum_amounts"] = [item]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="duplicate base role: denominator"):
        load_config_bundle(config_dir)

    item = _minimum_amount()
    item["metrics"] = []
    documents["analytics.yml"]["minimum_amounts"] = [item]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="metrics must not be empty"):
        load_config_bundle(config_dir)

    item = _minimum_amount()
    item["metrics"].append(deepcopy(item["metrics"][0]))
    documents["analytics.yml"]["minimum_amounts"] = [item]
    _write_bundle(config_dir, documents)
    with pytest.raises(
        ConfigValidationError, match="duplicate minimum amount metric code: loans_to_deposits"
    ):
        load_config_bundle(config_dir)

    # Unknown metric and unknown role are cross-validated against metrics.yml.
    item = _minimum_amount()
    item["metrics"][0]["metric_code"] = "missing_metric"
    documents["analytics.yml"]["minimum_amounts"] = [item]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="references unknown metric missing_metric"):
        load_config_bundle(config_dir)

    item = _minimum_amount()
    item["metrics"][0]["base_roles"] = ["unknown_role"]
    documents["analytics.yml"]["minimum_amounts"] = [item]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="unknown input role unknown_role"):
        load_config_bundle(config_dir)

    # Duplicate definition code and two active definitions for the same metric are rejected.
    documents = _valid_documents()
    documents["analytics.yml"]["minimum_amounts"] = [_minimum_amount(), _minimum_amount()]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="duplicate minimum amount code"):
        load_config_bundle(config_dir)

    second = _minimum_amount()
    second["code"] = "other_minimum"
    documents["analytics.yml"]["minimum_amounts"] = [_minimum_amount(), second]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="metric with an active minimum amount"):
        load_config_bundle(config_dir)

    second["lifecycle"] = "retired"
    _write_bundle(config_dir, documents)
    assert len(load_config_bundle(config_dir).analytics.minimum_amounts) == 2


def test_analytics_percentile_contract_and_extra_fields_rejected(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["analytics.yml"]["percentiles"] = [_percentile()]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    bundle = load_config_bundle(config_dir)
    assert len(bundle.analytics.percentiles) == 1
    assert bundle.analytics.percentiles[0].code == "historical_percentile"

    documents["analytics.yml"]["percentiles"][0]["extra_key"] = "forbidden"
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="Extra inputs are not permitted"):
        load_config_bundle(config_dir)


def test_analytics_percentile_window_and_minimum_observations_bounds(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"

    documents = _valid_documents()
    item = _percentile()
    item["window_months"] = 13
    item["minimum_observations"] = 13
    documents["analytics.yml"]["percentiles"] = [item]
    _write_bundle(config_dir, documents)
    assert load_config_bundle(config_dir).analytics.percentiles[0].minimum_observations == 13

    item["minimum_observations"] = 12
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="greater than or equal to 13"):
        load_config_bundle(config_dir)

    item["minimum_observations"] = 14
    _write_bundle(config_dir, documents)
    with pytest.raises(
        ConfigValidationError, match="minimum_observations must not exceed window_months"
    ):
        load_config_bundle(config_dir)


def test_analytics_percentile_codes_and_metric_references_validated(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"

    documents = _valid_documents()
    documents["analytics.yml"]["percentiles"] = [_percentile(), _percentile()]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="duplicate percentile code"):
        load_config_bundle(config_dir)

    documents = _valid_documents()
    item = _percentile()
    item["metric_codes"] = ["loans_to_deposits", "loans_to_deposits"]
    documents["analytics.yml"]["percentiles"] = [item]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="duplicate metric code: loans_to_deposits"):
        load_config_bundle(config_dir)

    item["metric_codes"] = ["missing_metric"]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="references unknown metric missing_metric"):
        load_config_bundle(config_dir)

    item["metric_codes"] = []
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="metric_codes must not be empty"):
        load_config_bundle(config_dir)


@pytest.mark.parametrize(
    ("comparability", "match"),
    [
        ([], "comparability must not be empty"),
        (["EXACT", "EXACT"], "duplicate comparability class"),
        (["PROXY"], "percentile comparability cannot include PROXY"),
        (["NOT_COMPARABLE"], "percentile comparability cannot include NOT_COMPARABLE"),
    ],
)
def test_analytics_percentile_comparability_validation(
    tmp_path: Path, comparability: list[str], match: str
) -> None:
    documents = _valid_documents()
    item = _percentile()
    item["comparability"] = comparability
    documents["analytics.yml"]["percentiles"] = [item]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match=match):
        load_config_bundle(config_dir)


def _ranking() -> dict[str, Any]:
    return {
        "code": "comparable_bank_ranking",
        "definition_version": 1,
        "label": "Comparable bank ranking",
        "lifecycle": "active",
        "comparability": ["EXACT"],
        "order": "descending",
        "tie_method": "competition",
        "minimum_banks": 2,
        "methodology_description": "Strict ranking of covered banks by exact metric value.",
        "metric_codes": ["loans_to_deposits"],
    }


def test_analytics_ranking_contract_extra_fields_and_shared_hash(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["analytics.yml"]["percentiles"] = [_percentile()]
    documents["analytics.yml"]["rankings"] = [_ranking()]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    bundle = load_config_bundle(config_dir)
    assert len(bundle.analytics.rankings) == 1
    ranking = bundle.analytics.rankings[0]
    percentile = bundle.analytics.percentiles[0]
    assert ranking.code == "comparable_bank_ranking"
    assert len(analytics_definition_hash(ranking)) == 64
    assert analytics_definition_hash(percentile) == percentile_definition_hash(percentile)

    documents["analytics.yml"]["rankings"][0]["extra_key"] = "forbidden"
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="Extra inputs are not permitted"):
        load_config_bundle(config_dir)


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("minimum_banks", 1, "greater than or equal to 2"),
        ("minimum_banks", True, "valid integer"),
        ("order", "ascending", "Input should be"),
        ("tie_method", "dense", "Input should be"),
    ],
)
def test_analytics_ranking_bounds_and_vocabularies(
    tmp_path: Path, field: str, value: object, match: str
) -> None:
    documents = _valid_documents()
    item = _ranking()
    item[field] = value
    documents["analytics.yml"]["rankings"] = [item]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match=match):
        load_config_bundle(config_dir)


def test_analytics_ranking_codes_and_metric_references_validated(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"

    documents = _valid_documents()
    documents["analytics.yml"]["rankings"] = [_ranking(), _ranking()]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="duplicate ranking code"):
        load_config_bundle(config_dir)

    documents = _valid_documents()
    item = _ranking()
    item["metric_codes"] = ["loans_to_deposits", "loans_to_deposits"]
    documents["analytics.yml"]["rankings"] = [item]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="duplicate metric code: loans_to_deposits"):
        load_config_bundle(config_dir)

    item["metric_codes"] = ["missing_metric"]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="references unknown metric missing_metric"):
        load_config_bundle(config_dir)

    item["metric_codes"] = []
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="metric_codes must not be empty"):
        load_config_bundle(config_dir)


@pytest.mark.parametrize(
    ("comparability", "match"),
    [
        ([], "comparability must not be empty"),
        (["EXACT", "EXACT"], "duplicate comparability class"),
        (["PROXY"], "ranking comparability cannot include PROXY"),
        (["NOT_COMPARABLE"], "ranking comparability cannot include NOT_COMPARABLE"),
    ],
)
def test_analytics_ranking_comparability_validation(
    tmp_path: Path, comparability: list[str], match: str
) -> None:
    documents = _valid_documents()
    item = _ranking()
    item["comparability"] = comparability
    documents["analytics.yml"]["rankings"] = [item]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)

    with pytest.raises(ConfigValidationError, match=match):
        load_config_bundle(config_dir)


def _driver() -> dict[str, Any]:
    return {
        "code": "ratio_input_effects",
        "definition_version": 1,
        "label": "Ratio input effects",
        "lifecycle": "active",
        "method": "midpoint",
        "comparability": ["EXACT"],
        "methodology_description": "Midpoint decomposition of a ratio change.",
        "metrics": [
            {
                "metric_code": "loans_to_deposits",
                "numerator_role": "numerator",
                "denominator_role": "denominator",
            }
        ],
    }


def _alert_percentile() -> dict[str, Any]:
    return {
        "code": "historical_extreme",
        "definition_version": 1,
        "label": "Historical extreme",
        "lifecycle": "active",
        "kind": "percentile_extreme",
        "comparability": ["EXACT"],
        "percentile_code": "historical_percentile",
        "percentile_definition_version": 1,
        "low": 5,
        "high": 95,
        "methodology_description": "Flags extreme historical percentiles.",
        "metric_codes": ["loans_to_deposits"],
    }


def _alert_largest_change() -> dict[str, Any]:
    return {
        "code": "largest_monthly_change",
        "definition_version": 1,
        "label": "Largest monthly change",
        "lifecycle": "active",
        "kind": "largest_change",
        "comparability": ["EXACT"],
        "window_months": 36,
        "minimum_changes": 12,
        "methodology_description": "Flags the largest monthly change in the window.",
        "metric_codes": ["loans_to_deposits"],
    }


def _alert_missing_value() -> dict[str, Any]:
    return {
        "code": "missing_value",
        "definition_version": 1,
        "label": "Missing value",
        "lifecycle": "active",
        "kind": "missing_value",
        "comparability": ["EXACT"],
        "methodology_description": "Flags a newly missing value when another bank has one.",
        "metric_codes": ["loans_to_deposits"],
    }


def test_analytics_driver_validation_and_hash(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    documents = _valid_documents()
    documents["analytics.yml"]["drivers"] = [_driver()]
    _write_bundle(config_dir, documents)

    bundle = load_config_bundle(config_dir)
    assert len(bundle.analytics.drivers) == 1
    assert len(analytics_definition_hash(bundle.analytics.drivers[0])) == 64

    # Wrong role not declared in metric inputs.
    bad_role = _driver()
    bad_role["metrics"][0]["numerator_role"] = "unknown_role"
    documents["analytics.yml"]["drivers"] = [bad_role]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="unknown input role unknown_role"):
        load_config_bundle(config_dir)

    # Identical numerator and denominator roles.
    same_role = _driver()
    same_role["metrics"][0]["denominator_role"] = "numerator"
    documents["analytics.yml"]["drivers"] = [same_role]
    _write_bundle(config_dir, documents)
    with pytest.raises(
        ConfigValidationError, match="numerator_role and denominator_role must be different"
    ):
        load_config_bundle(config_dir)

    # PROXY comparability rejected.
    proxy_driver = _driver()
    proxy_driver["comparability"] = ["PROXY"]
    documents["analytics.yml"]["drivers"] = [proxy_driver]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="driver comparability cannot include PROXY"):
        load_config_bundle(config_dir)

    # Unknown metric rejected.
    unknown_metric = _driver()
    unknown_metric["metrics"][0]["metric_code"] = "missing_metric"
    documents["analytics.yml"]["drivers"] = [unknown_metric]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="references unknown metric missing_metric"):
        load_config_bundle(config_dir)


def test_analytics_alerts_validation_foreign_params_percentile_ref_and_bounds(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    documents = _valid_documents()
    documents["analytics.yml"]["percentiles"] = [_percentile()]
    documents["analytics.yml"]["alerts"] = [
        _alert_percentile(),
        _alert_largest_change(),
        _alert_missing_value(),
    ]
    _write_bundle(config_dir, documents)

    bundle = load_config_bundle(config_dir)
    assert len(bundle.analytics.alerts) == 3
    for item in bundle.analytics.alerts:
        assert len(analytics_definition_hash(item)) == 64

    # Foreign parameters rejected for every kind (including explicit null).
    foreign_cases = [
        (_alert_percentile(), {"window_months": 36}),
        (_alert_percentile(), {"minimum_changes": None}),
        (_alert_largest_change(), {"low": 5}),
        (_alert_largest_change(), {"percentile_code": "historical_percentile"}),
        (_alert_missing_value(), {"window_months": 36}),
        (_alert_missing_value(), {"low": 5}),
    ]
    for base_alert, extra in foreign_cases:
        documents = _valid_documents()
        documents["analytics.yml"]["percentiles"] = [_percentile()]
        documents["analytics.yml"]["alerts"] = [{**base_alert, **extra}]
        _write_bundle(config_dir, documents)
        with pytest.raises(ConfigValidationError, match="Extra inputs are not permitted"):
            load_config_bundle(config_dir)

    # Percentile reference that does not exist (code or version).
    for patch in (
        {"percentile_code": "missing_percentile"},
        {"percentile_definition_version": 2},
    ):
        documents = _valid_documents()
        documents["analytics.yml"]["percentiles"] = [_percentile()]
        documents["analytics.yml"]["alerts"] = [{**_alert_percentile(), **patch}]
        _write_bundle(config_dir, documents)
        with pytest.raises(ConfigValidationError, match="references unknown percentile"):
            load_config_bundle(config_dir)

    # Referenced percentile exists but does not cover the alert's metric.
    documents = _valid_documents()
    second_metric = deepcopy(documents["metrics.yml"]["metrics"][0])
    second_metric["code"] = "other_metric"
    documents["metrics.yml"]["metrics"].append(second_metric)
    documents["analytics.yml"]["percentiles"] = [_percentile()]
    alert_uncovered = _alert_percentile()
    alert_uncovered["metric_codes"] = ["other_metric"]
    documents["analytics.yml"]["alerts"] = [alert_uncovered]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="is not covered by percentile"):
        load_config_bundle(config_dir)

    # low >= high rejected.
    for low, high in ((50, 50), (95, 5)):
        documents = _valid_documents()
        documents["analytics.yml"]["percentiles"] = [_percentile()]
        documents["analytics.yml"]["alerts"] = [
            {**_alert_percentile(), "low": low, "high": high}
        ]
        _write_bundle(config_dir, documents)
        with pytest.raises(ConfigValidationError, match="low must be less than high"):
            load_config_bundle(config_dir)

    # largest_change minimum_changes bound and PROXY rejection.
    documents = _valid_documents()
    documents["analytics.yml"]["alerts"] = [
        {**_alert_largest_change(), "window_months": 12, "minimum_changes": 11}
    ]
    _write_bundle(config_dir, documents)
    with pytest.raises(
        ConfigValidationError, match="minimum_changes must not exceed window_months - 2"
    ):
        load_config_bundle(config_dir)

    documents = _valid_documents()
    documents["analytics.yml"]["alerts"] = [{**_alert_missing_value(), "comparability": ["PROXY"]}]
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="alert comparability cannot include PROXY"):
        load_config_bundle(config_dir)


def test_analytics_allows_one_active_ranking_per_metric(tmp_path: Path) -> None:
    documents = _valid_documents()
    second = _ranking()
    second["code"] = "another_ranking"
    documents["analytics.yml"]["rankings"] = [_ranking(), second]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="metric with an active ranking"):
        load_config_bundle(config_dir)

    second["lifecycle"] = "retired"
    _write_bundle(config_dir, documents)
    assert len(load_config_bundle(config_dir).analytics.rankings) == 2


@pytest.mark.parametrize(
    ("alert_patch", "percentile_patch", "match"),
    [
        ({"comparability": ["HARMONIZED"]}, {}, "allows a comparability that percentile"),
        ({"comparability": ["EXACT", "HARMONIZED"]}, {}, "allows a comparability that percentile"),
        ({}, {"lifecycle": "retired"}, "needs an active percentile"),
        ({}, {"lifecycle": "draft"}, "needs an active percentile"),
    ],
)
def test_an_active_extreme_alert_needs_a_percentile_that_can_feed_it(
    tmp_path: Path, alert_patch: dict[str, Any], percentile_patch: dict[str, Any], match: str
) -> None:
    documents = _valid_documents()
    documents["analytics.yml"]["percentiles"] = [{**_percentile(), **percentile_patch}]
    documents["analytics.yml"]["alerts"] = [{**_alert_percentile(), **alert_patch}]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match=match):
        load_config_bundle(config_dir)


@pytest.mark.parametrize(
    "patch",
    [
        {"constant_offset": 5},
        {"numerator_role": "denominator", "denominator_role": "numerator"},
    ],
)
def test_a_driver_matches_the_formula_of_its_metric(
    tmp_path: Path, patch: dict[str, Any]
) -> None:
    documents = _valid_documents()
    driver = _driver()
    driver["metrics"][0].update(patch)
    documents["analytics.yml"]["drivers"] = [driver]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="does not match the formula"):
        load_config_bundle(config_dir)


def test_analytics_allows_one_active_driver_per_metric(tmp_path: Path) -> None:
    documents = _valid_documents()
    documents["analytics.yml"]["drivers"] = [_driver(), {**_driver(), "code": "other_driver"}]
    config_dir = tmp_path / "config"
    _write_bundle(config_dir, documents)
    with pytest.raises(ConfigValidationError, match="metric with an active driver"):
        load_config_bundle(config_dir)
