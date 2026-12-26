"""Typed editorial configuration contracts."""

from mx_bank_monitor.config.loader import (
    ConfigValidationError,
    load_analytics_document,
    load_config_bundle,
)
from mx_bank_monitor.config.models import (
    AnalyticsDocument,
    ConfigBundle,
    PercentileDefinition,
    RankingDefinition,
    RankingOrder,
    RankingTieMethod,
    analytics_definition_hash,
    normalize_institution_alias,
    percentile_definition_hash,
)

__all__ = [
    "AnalyticsDocument",
    "ConfigBundle",
    "ConfigValidationError",
    "PercentileDefinition",
    "RankingDefinition",
    "RankingOrder",
    "RankingTieMethod",
    "analytics_definition_hash",
    "load_analytics_document",
    "load_config_bundle",
    "normalize_institution_alias",
    "percentile_definition_hash",
]
