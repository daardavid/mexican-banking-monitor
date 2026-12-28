from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ValidationError
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode

from mx_bank_monitor.config.models import (
    AnalyticsDocument,
    ConceptsDocument,
    ConfigBundle,
    DefinitionLifecycle,
    InstitutionsDocument,
    MappingsDocument,
    MetricsDocument,
    ReportingScopesDocument,
    SaverAlertsDocument,
    SourcesDocument,
)
from mx_bank_monitor.config.savings_models import SavingsRatesDocument
from mx_bank_monitor.domain.metric_engine import METRIC_IMPLEMENTATIONS


class ConfigValidationError(ValueError):
    """A deterministic, user-correctable editorial configuration failure."""


class UniqueKeySafeLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate mapping keys."""


def _construct_unique_mapping(
    loader: UniqueKeySafeLoader, node: MappingNode, deep: bool = False
) -> dict[object, object]:
    loader.flatten_mapping(node)
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as error:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found an unhashable mapping key",
                key_node.start_mark,
            ) from error
        if duplicate:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)

DOCUMENTS: tuple[tuple[str, type[BaseModel]], ...] = (
    ("sources.yml", SourcesDocument),
    ("institutions.yml", InstitutionsDocument),
    ("reporting_scopes.yml", ReportingScopesDocument),
    ("concepts.yml", ConceptsDocument),
    ("mappings.yml", MappingsDocument),
    ("metrics.yml", MetricsDocument),
    ("analytics.yml", AnalyticsDocument),
    ("saver_alerts.yml", SaverAlertsDocument),
)


def _format_validation_error(path: Path, error: ValidationError) -> str:
    messages: list[str] = []
    for detail in error.errors(include_url=False, include_input=False):
        location = ".".join(str(part) for part in detail["loc"]) or "document"
        messages.append(f"{path}: {location}: {detail['msg']}")
    return "\n".join(messages)


def _format_yaml_error(path: Path, error: yaml.YAMLError) -> str:
    problem = getattr(error, "problem", None) or "invalid YAML syntax"
    mark = getattr(error, "problem_mark", None)
    location = ""
    if mark is not None:
        location = f" at line {mark.line + 1}, column {mark.column + 1}"
    return f"{path}: invalid YAML{location}: {problem}"


def _read_yaml_document(path: Path) -> object:
    if not path.is_file():
        raise ConfigValidationError(f"missing required configuration file: {path}")
    try:
        return yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueKeySafeLoader)
    except yaml.YAMLError as error:
        raise ConfigValidationError(_format_yaml_error(path, error)) from None
    except (OSError, UnicodeError) as error:
        raise ConfigValidationError(
            f"{path}: could not read configuration ({type(error).__name__})"
        ) from None


def _load_document[DocumentT: BaseModel](path: Path, model: type[DocumentT]) -> DocumentT:
    raw = _read_yaml_document(path)
    try:
        return model.model_validate(raw)
    except ValidationError as error:
        raise ConfigValidationError(_format_validation_error(path, error)) from None


def load_analytics_document(path: Path) -> AnalyticsDocument:
    """Load and validate analytics.yml by itself for read-only consumers."""
    return _load_document(path, AnalyticsDocument)


def load_saver_alerts_document(path: Path) -> SaverAlertsDocument:
    """Load and validate saver_alerts.yml by itself for read-only consumers."""
    return _load_document(path, SaverAlertsDocument)


def load_savings_rates_document(
    path: Path, *, allow_missing_context: bool = False
) -> SavingsRatesDocument:
    """Load and validate savings_rates.yml by itself.

    ``allow_missing_context`` is only for the review command that prints current
    fingerprints. It fills placeholder hashes so a newly added pattern can be
    inspected before the maintainer commits its reviewed fingerprints.
    """
    if not allow_missing_context:
        return _load_document(path, SavingsRatesDocument)
    raw = _read_yaml_document(path)
    if isinstance(raw, dict):
        products = raw.get("products")
        if isinstance(products, list):
            for product in products:
                if not isinstance(product, dict):
                    continue
                if product.get("link_only") or product.get("pattern") is None:
                    continue
                placeholder: dict[str, object] = {"pattern": "0" * 64}
                if product.get("gat_pattern") is not None:
                    placeholder["gat_pattern"] = "0" * 64
                requires = product.get("requires")
                if isinstance(requires, list) and requires:
                    placeholder["requires"] = ["0" * 64] * len(requires)
                if product.get("cross_check") is not None:
                    placeholder["cross_check"] = "0" * 64
                if product.get("valid_until_pattern") is not None:
                    placeholder["valid_until"] = "0" * 64
                product["context_fingerprints"] = placeholder
    try:
        return SavingsRatesDocument.model_validate(raw)
    except ValidationError as error:
        raise ConfigValidationError(_format_validation_error(path, error)) from None


def load_config_bundle(
    config_dir: Path,
) -> ConfigBundle:
    """Load and cross-validate the complete version-controlled editorial bundle."""
    loaded: dict[str, BaseModel] = {}
    for filename, model in DOCUMENTS:
        loaded[filename.removesuffix(".yml")] = _load_document(config_dir / filename, model)

    try:
        bundle = ConfigBundle.model_validate(loaded)
    except ValidationError as error:
        raise ConfigValidationError(_format_validation_error(config_dir, error)) from None

    for metric in bundle.metrics.metrics:
        if metric.lifecycle != DefinitionLifecycle.ACTIVE:
            continue
        implementation = METRIC_IMPLEMENTATIONS.get(metric.implementation_key or "")
        if implementation is None:
            raise ConfigValidationError(
                f"{config_dir / 'metrics.yml'}: active metric {metric.code} has no "
                "registered implementation"
            )
        if implementation.roles != {item.role for item in metric.inputs}:
            raise ConfigValidationError(
                f"{config_dir / 'metrics.yml'}: active metric {metric.code} must declare "
                f"exactly the input roles {sorted(implementation.roles)}"
            )
    for mapping in bundle.mappings.mappings:
        if (
            mapping.lifecycle == DefinitionLifecycle.ACTIVE
            and mapping.transformation_key is not None
        ):
            raise ConfigValidationError(
                f"{config_dir / 'mappings.yml'}: active mapping transformation "
                f"{mapping.transformation_key} cannot be validated before the executable "
                "transformation registry exists"
            )
    return bundle
