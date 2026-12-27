"""Backtest and Spanish report for saver alert rules (CSV exports, no network)."""

from __future__ import annotations

import calendar
import csv
import json
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from mx_bank_monitor.config import load_analytics_document, load_saver_alerts_document
from mx_bank_monitor.config.models import (
    AnalyticsDocument,
    DefinitionLifecycle,
    IcapBelowMinimumRuleDefinition,
    MonthlySummaryRuleDefinition,
    NicapCategoryDropRuleDefinition,
    SaverAlertsDocument,
    SofipoMissingDataRuleDefinition,
    UnusualDelinquencyRiseRuleDefinition,
)
from mx_bank_monitor.domain.saver_alerts import (
    IcapBelowMinimumRule,
    MinimumBaseRule,
    MonthlySummaryRule,
    NicapCategoryDropRule,
    SaverAlert,
    SaverAlertRule,
    SaverExclusion,
    SaverLifecycle,
    SaverObservation,
    SofipoMissingDataRule,
    UnusualDelinquencyRiseRule,
    clean_subject_label,
    evaluate_saver_alerts,
    format_month_es,
    observation_is_visible,
    summary_icap_notes,
)

_WARNING_KINDS = (
    "nicap_category_drop",
    "icap_below_minimum",
    "unusual_delinquency_rise",
    "sofipo_missing_data",
)
_ALL_KINDS = (*_WARNING_KINDS, "monthly_summary")
_LABELS = {
    "nicap_category_drop": "Caída de categoría NICAP",
    "icap_below_minimum": "ICAP por debajo de 10.5%",
    "unusual_delinquency_rise": "Alza inusual de morosidad (IMOR)",
    "sofipo_missing_data": "SOFIPO sin dato de capital",
    "monthly_summary": "Resumen mensual (digest)",
}
_REVERSED = "se revirtió en 3 meses"
_NOT_REVERSED = "no se revirtió en 3 meses"
_PENDING = "sin tiempo para saber"
_NOT_APPLICABLE = "no aplica"
_CAME_CLOSURE = date(2025, 6, 13)
_CAME_CODE = "027038"
_CAME_LABEL = "Consejo de Asistencia al Microemprendedor (CAME)"
_CAME_SOURCE = "Federación Atlántico Pacífico, aviso NICAP"
_VALID_CATEGORIES = {"1", "2", "3", "4"}


class SaverBacktestError(ValueError):
    """Raised when the CSV inputs or saver alert configuration can't be used."""


@dataclass(frozen=True, slots=True)
class MinimumBaseConfig:
    rule: MinimumBaseRule
    base_roles: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CamePublicDate:
    month_end: date
    category: str
    nicap_percent: Decimal
    first_public_date: date | None
    date_status: str
    note: str


@dataclass(frozen=True, slots=True)
class KnownClosure:
    subject_code: str
    name: str
    event: str
    date_text: str
    date: date
    source_url: str


@dataclass(frozen=True, slots=True)
class SaverBacktestResult:
    alerts_path: Path
    report_path: Path
    total_alerts: int
    warning_alerts: int


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _add_months(period_end: date, months: int) -> date:
    year, month_zero = divmod(period_end.year * 12 + period_end.month - 1 + months, 12)
    return _month_end(year, month_zero + 1)


def _month_range(first: date, last: date) -> tuple[date, ...]:
    count = (last.year - first.year) * 12 + last.month - first.month + 1
    return tuple(_add_months(first, index) for index in range(max(count, 0)))


def _parse_decimal(raw: str, label: str) -> Decimal:
    try:
        value = Decimal(raw.strip())
    except InvalidOperation:
        raise SaverBacktestError(f"{label} is not an exact decimal: {raw!r}") from None
    if not value.is_finite():
        raise SaverBacktestError(f"{label} is not finite")
    return value


def _parse_date(raw: str, label: str) -> date:
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        raise SaverBacktestError(f"{label} is not an ISO date: {raw!r}") from None


def _optional_decimal(raw: str, label: str) -> Decimal | None:
    return None if not raw.strip() else _parse_decimal(raw, label)


def _optional_date(raw: str, label: str) -> date | None:
    return None if not raw.strip() else _parse_date(raw, label)


def _read_csv(path: Path, required: tuple[str, ...]) -> list[dict[str, str]]:
    if not path.is_file():
        raise SaverBacktestError(f"file not found: {path}")
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None:
                raise SaverBacktestError(f"{path} has no header")
            missing = [c for c in required if c not in reader.fieldnames]
            if missing:
                raise SaverBacktestError(f"{path} is missing columns: {', '.join(missing)}")
            return [{k: "" if v is None else v for k, v in row.items() if k} for row in reader]
    except (OSError, UnicodeError, csv.Error) as error:
        raise SaverBacktestError(f"{path} could not be read: {type(error).__name__}") from None


def _indicator_source(raw: str, indicator: str) -> str:
    text = raw.strip()
    if not text:
        return f"CNBV ({indicator})"
    try:
        parsed: Any = json.loads(text)
    except json.JSONDecodeError:
        return text
    names: list[str] = []
    for item in parsed if isinstance(parsed, list) else ():
        if isinstance(item, dict):
            name = item.get("file_name") or item.get("name")
            if isinstance(name, str) and name.strip() and name.strip() not in names:
                names.append(name.strip())
    return "CNBV " + ", ".join(names) if names else text


def _metric_source(inputs: list[Any]) -> str:
    names: list[str] = []
    for item in inputs:
        if not isinstance(item, dict):
            continue
        locator = item.get("source_locator")
        name: str | None = None
        if isinstance(locator, dict):
            member = locator.get("member") or locator.get("file_name")
            name = member.strip() if isinstance(member, str) and member.strip() else None
        url = item.get("source_url")
        if name is None and isinstance(url, str) and url.strip():
            name = url.strip().rsplit("/", 1)[-1]
        if name is not None and name not in names:
            names.append(name)
    return "CNBV " + ", ".join(names) if names else "CNBV Serie Histórica Banca Múltiple"


def saver_domain_rules(document: SaverAlertsDocument) -> tuple[SaverAlertRule, ...]:
    rules: list[SaverAlertRule] = []
    icap_reference = next(
        (
            item.minimum_percent
            for item in document.rules
            if isinstance(item, IcapBelowMinimumRuleDefinition)
            and item.indicator == "bank_icap"
        ),
        None,
    )
    for item in document.rules:
        code, version = item.code, item.definition_version
        lifecycle: SaverLifecycle = item.lifecycle.value
        if isinstance(item, NicapCategoryDropRuleDefinition):
            rules.append(
                NicapCategoryDropRule(
                    code, version, item.indicator, tuple(item.valid_categories), lifecycle
                )
            )
        elif isinstance(item, IcapBelowMinimumRuleDefinition):
            rules.append(
                IcapBelowMinimumRule(
                    code,
                    version,
                    item.indicator,
                    item.minimum_percent,
                    lifecycle,
                )
            )
        elif isinstance(item, UnusualDelinquencyRiseRuleDefinition):
            rules.append(
                UnusualDelinquencyRiseRule(
                    code,
                    version,
                    item.indicator,
                    item.window_months,
                    item.minimum_changes,
                    item.minimum_rise_percentage_points,
                    lifecycle,
                )
            )
        elif isinstance(item, SofipoMissingDataRuleDefinition):
            rules.append(SofipoMissingDataRule(code, version, item.indicator, lifecycle))
        elif isinstance(item, MonthlySummaryRuleDefinition):
            rules.append(
                MonthlySummaryRule(
                    code,
                    version,
                    tuple(item.indicators),
                    item.icap_note_below_percent,
                    icap_reference,
                    lifecycle,
                )
            )
        else:
            raise SaverBacktestError(f"unsupported saver alert kind for {item.code}")
    return tuple(rules)


def minimum_base_configs(document: AnalyticsDocument) -> tuple[MinimumBaseConfig, ...]:
    return tuple(
        MinimumBaseConfig(
            MinimumBaseRule(
                spec.metric_code, definition.minimum_amount, definition.unit_code, spec.base_divisor
            ),
            tuple(spec.base_roles),
        )
        for definition in document.minimum_amounts
        if definition.lifecycle is DefinitionLifecycle.ACTIVE
        for spec in definition.metrics
    )


def _referenced_indicators(document: SaverAlertsDocument) -> set[str]:
    indicators: set[str] = set()
    for item in document.rules:
        if isinstance(item, MonthlySummaryRuleDefinition):
            indicators.update(item.indicators)
        else:
            indicators.add(item.indicator)
    return indicators


def _load_indicator_observations(path: Path, indicators: set[str]) -> list[SaverObservation]:
    required = (
        "indicator_code",
        "subject_code",
        "subject_label",
        "period_end",
        "indicator_value",
        "category",
        "sources",
    )
    observations: list[SaverObservation] = []
    for row in _read_csv(path, required):
        indicator = row["indicator_code"].strip()
        if indicator not in indicators:
            continue
        subject_code = row["subject_code"].strip()
        observations.append(
            SaverObservation(
                indicator,
                subject_code,
                clean_subject_label(row["subject_label"].strip()) or subject_code,
                _parse_date(row["period_end"], "period_end"),
                _optional_decimal(row["indicator_value"], "indicator_value"),
                row["category"].strip() or None,
                _indicator_source(row["sources"], indicator),
                _optional_date(row.get("public_on", ""), "public_on"),
                verification_status=row.get("verification_status", "").strip() or None,
                status_reason=row.get("status_reason", "").strip() or None,
            )
        )
    return observations


def _base_amount(
    inputs: list[Any], config: MinimumBaseConfig | None, key: str
) -> tuple[Decimal | None, str | None]:
    if config is None:
        return None, None
    roles: dict[str, tuple[Decimal, str]] = {}
    for item in inputs:
        if not isinstance(item, dict) or item.get("role") not in config.base_roles:
            continue
        role = str(item["role"])
        raw_value, raw_unit = item.get("value"), item.get("unit_code")
        if role in roles or not isinstance(raw_value, str) or not isinstance(raw_unit, str):
            raise SaverBacktestError(f"invalid base input for {key}")
        roles[role] = (_parse_decimal(raw_value, f"input {role} value"), raw_unit)
    if any(role not in roles for role in config.base_roles):
        raise SaverBacktestError(f"missing base role for {key}")
    total = Decimal(0)
    for role in config.base_roles:
        value, unit = roles[role]
        if unit != config.rule.unit_code:
            raise SaverBacktestError(f"base role must use {config.rule.unit_code}")
        total += value
    return total, config.rule.unit_code


def _load_metric_observations(
    path: Path,
    indicators: set[str],
    base_configs: Mapping[str, MinimumBaseConfig],
    exclusions: Counter[str],
) -> list[SaverObservation]:
    required = (
        "metric_code",
        "institution_code",
        "institution_label",
        "period_end",
        "metric_value",
        "inputs",
    )
    observations: list[SaverObservation] = []
    for row in _read_csv(path, required):
        metric_code = row["metric_code"].strip()
        if metric_code not in indicators:
            continue
        code = row["institution_code"].strip()
        period = _parse_date(row["period_end"], "period_end")
        if (row.get("comparability", "EXACT").strip() or "EXACT") != "EXACT":
            exclusions["not_exact_comparability"] += 1
            continue
        key = f"{metric_code}/{code}/{period.isoformat()}"
        try:
            parsed: Any = json.loads(row["inputs"])
        except json.JSONDecodeError:
            raise SaverBacktestError(f"{key} inputs are not JSON") from None
        if not isinstance(parsed, list):
            raise SaverBacktestError(f"{key} inputs not a list")
        base_amount, base_unit = _base_amount(parsed, base_configs.get(metric_code), key)
        label = clean_subject_label(row["institution_label"].strip()) or code
        observations.append(
            SaverObservation(
                metric_code,
                code,
                label,
                period,
                _parse_decimal(row["metric_value"], "metric_value"),
                None,
                _metric_source(parsed),
                _optional_date(row.get("public_on", ""), "public_on"),
                base_amount,
                base_unit,
            )
        )
    return observations


def load_observations(
    indicators_path: Path,
    metrics_path: Path,
    saver_document: SaverAlertsDocument,
    analytics_document: AnalyticsDocument,
) -> tuple[tuple[SaverObservation, ...], Counter[str]]:
    indicators = _referenced_indicators(saver_document)
    base_configs = {i.rule.indicator: i for i in minimum_base_configs(analytics_document)}
    exclusions: Counter[str] = Counter()
    observations = _load_indicator_observations(indicators_path, indicators)
    observations += _load_metric_observations(metrics_path, indicators, base_configs, exclusions)
    if not observations:
        raise SaverBacktestError("no relevant observations found in the CSV files")
    return tuple(observations), exclusions


def load_came_public_dates(path: Path) -> tuple[tuple[CamePublicDate, ...], Counter[str]]:
    required = ("month", "category", "nicap_percent", "first_public_date", "note")
    items: list[CamePublicDate] = []
    seen: set[date] = set()
    for row in _read_csv(path, required):
        month_raw = row["month"].strip()
        try:
            if len(month_raw) != 7 or month_raw[4] != "-":
                raise ValueError
            month_end = _month_end(int(month_raw[:4]), int(month_raw[5:]))
        except ValueError:
            raise SaverBacktestError(f"CAME month must use YYYY-MM: {month_raw!r}") from None
        if month_end in seen:
            raise SaverBacktestError(f"duplicate CAME month: {month_raw}")
        seen.add(month_end)
        category = row["category"].strip()
        status = row.get("date_status", "printed").strip() or "printed"
        if not category or status not in ("printed", "inferred"):
            raise SaverBacktestError(f"invalid CAME row for {month_raw}")
        items.append(
            CamePublicDate(
                month_end,
                category,
                _parse_decimal(row["nicap_percent"], f"CAME NICAP {month_raw}"),
                _optional_date(row["first_public_date"], f"CAME first_public_date {month_raw}"),
                status,
                row["note"].strip(),
            )
        )
    return tuple(items), Counter()


def came_observations(
    items: Sequence[CamePublicDate],
) -> tuple[tuple[SaverObservation, ...], Counter[str]]:
    exclusions: Counter[str] = Counter()
    observations: list[SaverObservation] = []
    for item in items:
        if item.first_public_date is None:
            exclusions["missing_public_date"] += 1
            continue
        observations.append(
            SaverObservation(
                "sofipo_nicap",
                _CAME_CODE,
                _CAME_LABEL,
                item.month_end,
                item.nicap_percent,
                item.category,
                _CAME_SOURCE,
                item.first_public_date,
            )
        )
    return tuple(observations), exclusions


def load_known_closures(path: Path) -> tuple[KnownClosure, ...]:
    required = ("subject_code", "name", "event", "date", "source_url")
    closures: list[KnownClosure] = []
    for row in _read_csv(path, required):
        values = [row[key].strip() for key in required]
        if any(not value for value in values):
            raise SaverBacktestError(f"known closure has an empty field: {row}")
        date_text = values[3]
        try:
            resolved = (
                _month_end(int(date_text[:4]), int(date_text[5:]))
                if len(date_text) == 7
                else _parse_date(date_text, "known closure date")
            )
        except ValueError:
            raise SaverBacktestError(f"invalid known closure date: {date_text!r}") from None
        closures.append(
            KnownClosure(values[0], values[1], values[2], date_text, resolved, values[4])
        )
    return tuple(closures)


def _reversal_status(
    alert: SaverAlert,
    rule: SaverAlertRule | None,
    visible_by_subject: Mapping[tuple[str, str], tuple[SaverObservation, ...]],
    max_month: date,
) -> str:
    if alert.alert_kind == "monthly_summary":
        return _NOT_APPLICABLE
    if alert.period_end > _add_months(max_month, -3):
        return _PENDING
    window_end = _add_months(alert.period_end, 3)
    later = [
        i
        for i in visible_by_subject.get((alert.indicator, alert.subject_code), ())
        if alert.period_end < i.period_end <= window_end
    ]
    cats = [(i.category or "").strip().upper() for i in later]
    if alert.alert_kind == "nicap_category_drop" and alert.previous_category is not None:
        hit = any(c in _VALID_CATEGORIES and int(c) <= int(alert.previous_category) for c in cats)
    elif alert.alert_kind == "sofipo_missing_data":
        hit = any(c in _VALID_CATEGORIES for c in cats)
    elif alert.alert_kind == "icap_below_minimum":
        if not isinstance(rule, IcapBelowMinimumRule):
            raise SaverBacktestError(f"missing ICAP rule for alert {alert.rule_code}")
        hit = any(i.value is not None and i.value >= rule.minimum_percent for i in later)
    else:
        hit = alert.previous_value is not None and any(
            i.value is not None and i.value <= alert.previous_value for i in later
        )
    return _REVERSED if hit else _NOT_REVERSED


def _annotate_reversals(
    alerts: Sequence[SaverAlert],
    rules: Sequence[SaverAlertRule],
    observations: Sequence[SaverObservation],
    minimum_bases: Sequence[MinimumBaseRule],
    max_month: date,
    excluded_subject_codes: Sequence[str] = (),
) -> list[tuple[SaverAlert, str]]:
    rules_by_code = {rule.code: rule for rule in rules}
    excluded = frozenset(excluded_subject_codes)
    visible: dict[tuple[str, str], list[SaverObservation]] = defaultdict(list)
    for item in observations:
        if item.subject_code not in excluded and observation_is_visible(item, minimum_bases):
            visible[(item.indicator, item.subject_code)].append(item)
    ordered = {k: tuple(sorted(v, key=lambda i: i.period_end)) for k, v in visible.items()}
    return [
        (a, _reversal_status(a, rules_by_code.get(a.rule_code), ordered, max_month)) for a in alerts
    ]


def _closure_after(alert: SaverAlert, closures: Sequence[KnownClosure]) -> bool:
    return any(c.subject_code == alert.subject_code and c.date > alert.period_end for c in closures)


def _median_decimal(values: Sequence[int]) -> Decimal:
    ordered = sorted(values)
    if not ordered:
        return Decimal(0)
    middle = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return Decimal(ordered[middle])
    return (Decimal(ordered[middle - 1]) + Decimal(ordered[middle])) / 2


def _format_decimal_es(value: Decimal, places: int = 1) -> str:
    return f"{value.quantize(Decimal(1).scaleb(-places)):f}"


def _three_institution_rates(
    warnings: Sequence[SaverAlert],
    observations: Sequence[SaverObservation],
    rules: Sequence[SaverAlertRule],
    excluded_subject_codes: Sequence[str],
) -> tuple[Decimal, Decimal, Decimal, int, int, int]:
    excluded = frozenset(excluded_subject_codes)
    sofipo_indicators = {
        rule.indicator
        for rule in rules
        if isinstance(rule, (NicapCategoryDropRule, SofipoMissingDataRule))
    }
    bank_indicators = {
        rule.indicator
        for rule in rules
        if isinstance(rule, (IcapBelowMinimumRule, UnusualDelinquencyRiseRule))
    }
    sofipo_months = {
        (item.subject_code, item.period_end)
        for item in observations
        if item.indicator in sofipo_indicators and item.subject_code not in excluded
    }
    bank_months = {
        (item.subject_code, item.period_end)
        for item in observations
        if item.indicator in bank_indicators and item.subject_code not in excluded
    }
    overall_months = sofipo_months | bank_months
    sofipo_warnings = sum(1 for item in warnings if item.indicator in sofipo_indicators)
    bank_warnings = sum(1 for item in warnings if item.indicator in bank_indicators)
    overall_warnings = sofipo_warnings + bank_warnings

    def annual_rate(count: int, month_count: int) -> Decimal:
        if not month_count:
            return Decimal(0)
        return Decimal(count) / Decimal(month_count) * 12 * 3

    return (
        annual_rate(sofipo_warnings, len(sofipo_months)),
        annual_rate(bank_warnings, len(bank_months)),
        annual_rate(overall_warnings, len(overall_months)),
        len(sofipo_months),
        len(bank_months),
        len(overall_months),
    )


def _md_escape(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def _table(
    headers: Sequence[str], rows: Sequence[Sequence[str]], numeric: Sequence[int] = ()
) -> list[str]:
    align = ["---:" if index in numeric else "---" for index in range(len(headers))]
    return [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(align) + " |",
        *("| " + " | ".join(row) + " |" for row in rows),
    ]


def _write_alerts_csv(path: Path, annotated: Sequence[tuple[SaverAlert, str]]) -> None:
    fields = (
        "alert_kind",
        "rule_code",
        "rule_version",
        "indicator",
        "subject_code",
        "subject_label",
        "period_end",
        "public_on",
        "previous_value",
        "previous_period",
        "new_value",
        "previous_category",
        "new_category",
        "change",
        "source",
        "text",
        "reversal_3m",
    )
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fields))
        writer.writeheader()
        for alert, reversal in annotated:
            values = [getattr(alert, f) for f in fields[:-1]] + [reversal]
            writer.writerow(
                {f: "" if v is None else str(v) for f, v in zip(fields, values, strict=True)}
            )


def _percent_text(value: Decimal | None, factor: Decimal) -> str:
    return "" if value is None else f"{value * factor:.2f}%"


def _values_text(alert: SaverAlert) -> tuple[str, str]:
    if alert.alert_kind == "nicap_category_drop":
        return f"categoría {alert.previous_category}", f"categoría {alert.new_category}"
    if alert.alert_kind == "sofipo_missing_data":
        return f"último: categoría {alert.previous_category or ''}", "sin dato"
    factor = Decimal(100) if alert.alert_kind == "unusual_delinquency_rise" else Decimal(1)
    return (_percent_text(alert.previous_value, factor), _percent_text(alert.new_value, factor))


def _build_report(
    *,
    annotated: Sequence[tuple[SaverAlert, str]],
    exclusions: Sequence[SaverExclusion],
    loader_exclusions: Counter[str],
    rules: Sequence[SaverAlertRule],
    observations: Sequence[SaverObservation],
    minimum_bases: Sequence[MinimumBaseRule],
    sensitivity_icap: Sequence[tuple[Decimal, int, int, int]],
    sensitivity_imor: Sequence[tuple[Decimal, int, int, int]],
    came_items: Sequence[CamePublicDate] | None,
    came_alerts: Sequence[SaverAlert],
    came_exclusions: Sequence[SaverExclusion],
    closures: Sequence[KnownClosure],
    excluded_subject_codes: Sequence[str],
    output_paths_note: str,
) -> str:
    months = _month_range(
        min(o.period_end for o in observations), max(o.period_end for o in observations)
    )
    alerts = [a for a, _ in annotated]
    warning_pairs = [(a, s) for a, s in annotated if a.alert_kind != "monthly_summary"]
    warnings = [a for a, _ in warning_pairs]
    summary_rule = next(
        (rule for rule in rules if isinstance(rule, MonthlySummaryRule)), None
    )
    summary_note_labels = (
        summary_icap_notes(summary_rule) if summary_rule is not None else {}
    )
    summary_note_rows: Counter[str] = Counter()
    summary_note_banks: dict[str, set[str]] = defaultdict(set)
    for alert in alerts:
        if (
            alert.alert_kind != "monthly_summary"
            or alert.indicator != "bank_icap"
            or summary_rule is None
            or alert.rule_code != summary_rule.code
        ):
            continue
        for note_kind, note_text in summary_note_labels.items():
            if alert.text.endswith(note_text):
                summary_note_rows[note_kind] += 1
                summary_note_banks[note_kind].add(alert.subject_code)
    counts: dict[date, Counter[str]] = {
        m: Counter(a.alert_kind for a in alerts if a.period_end == m) for m in months
    }
    reversed_alerts = [a for a, s in warning_pairs if s == _REVERSED]
    closed = [a for a in reversed_alerts if _closure_after(a, closures)]
    noise = [a for a in reversed_alerts if not _closure_after(a, closures)]
    subjects = {a.subject_code for a in warnings}
    total = len(warnings)
    (
        sofipo_rate,
        bank_rate,
        overall_rate,
        sofipo_months,
        bank_months,
        overall_months,
    ) = _three_institution_rates(warnings, observations, rules, excluded_subject_codes)
    avg_month = Decimal(total) / Decimal(len(months)) if months else Decimal(0)
    monthly_totals = [sum(counts[m][k] for k in _WARNING_KINDS) for m in months]
    missing = [a for a in warnings if a.alert_kind == "sofipo_missing_data"]
    missing_rev = [a for a in reversed_alerts if a.alert_kind == "sofipo_missing_data"]
    reader = next((x.count for x in exclusions if x.reason == "reader_problem_status"), 0)
    came_public = [a for a in came_alerts if a.alert_kind != "monthly_summary"]
    came_days = [
        (_CAME_CLOSURE - a.public_on).days
        for a in came_public
        if a.public_on is not None and a.public_on <= _CAME_CLOSURE
    ]
    last_days = min(came_days) if came_days else None
    lines: list[str] = [
        "# Retrospectiva de alertas para ahorradores",
        "## Resumen en español sencillo",
    ]
    lines += [
        f"- **Periodo y avisos:** {len(months)} meses, {total} avisos (sin el resumen mensual).",
        f"- **Avisos por mes:** {_format_decimal_es(avg_month, 2)} promedio; "
        f"máximo {max(monthly_totals, default=0)}/mes.",
        "- **3 instituciones:** si una persona tuviera 3 instituciones durante un año, según "
        "los meses-institución realmente observados, recibiría en promedio "
        f"{_format_decimal_es(sofipo_rate, 1)} avisos si las 3 fueran SOFIPOs, "
        f"{_format_decimal_es(bank_rate, 1)} si las 3 fueran bancos y "
        f"{_format_decimal_es(overall_rate, 1)} con el promedio de todas.",
        f"- **Posible ruido:** {len(reversed_alerts)} avisos se revirtieron en 3 meses; "
        f"{len(noise)} sin cierre documentado (posible ruido) y "
        f"{len(closed)} de instituciones que después cerraron.",
        "- **Cierres:** solo se listan CAME, Financiera Auxi y Acción y Evolución; otros "
        "cierres fuera del repositorio pueden subir el conteo de ruido.",
        f"- **CAME:** {len(came_public)} avisos de categoría con fecha pública impresa o "
        "inferida"
        + (f" (último, {last_days} días antes de la intervención)" if last_days else "")
        + "; el dato faltante de enero 2025 depende de lo que CNBV mostraba y no está probado.",
        f"- **Dato faltante de SOFIPO:** {len(missing)} avisos y {len(missing_rev)} "
        "reversiones en 3 meses.",
        f"- **Estado del lector:** {reader} filas not_verified o nicap_row_check_failed; no "
        "alertan (problema del lector, no dato faltante).",
        "- **Qué debes decidir:** aprobar o cambiar los umbrales (aviso de ICAP 10.5%, nota del "
        "resumen de ICAP 12%, IMOR 0.50 en 36 meses, NICAP 1 a 4, dato faltante) y pasar reglas "
        "de borrador a activas; también el resumen mensual.",
        "- **Límite:** las tablas públicas no guardan la fecha de publicación ni la versión "
        "de cada mes; solo CAME usa fechas públicas impresas o, en dos casos, inferidas.",
        "",
        "**Aviso de punto en el tiempo:** las tablas públicas no dicen cuándo se hizo público "
        "cada valor y guardan la versión de hoy. Esta retrospectiva usa el **mes del dato**; "
        "puede incluir valores que entonces no eran públicos o que cambiaron. Solo CAME usa "
        "fechas públicas (`config/came_public_dates.csv`).",
        "",
        "Las reglas están en `config/saver_alerts.yml` y todas son `draft`: sus umbrales son "
        "candidatos que una persona debe aprobar. Esta retrospectiva no guarda datos, no manda "
        "correos ni publica nada; no dicen que una institución sea segura o vaya a fallar.",
        "",
        "## Reglas usadas",
    ]
    rule_rows: list[list[str]] = []
    for rule in rules:
        if isinstance(rule, NicapCategoryDropRule):
            detail = (
                f"Indicador `{rule.indicator}`; categorías válidas "
                f"{', '.join(rule.valid_categories)}."
            )
        elif isinstance(rule, IcapBelowMinimumRule):
            level = format(rule.minimum_percent.normalize(), "f")
            detail = (
                f"Indicador `{rule.indicator}`; aviso cuando cruza de {level}% o más a menos "
                f"de {level}% (referencia general)."
            )
        elif isinstance(rule, UnusualDelinquencyRiseRule):
            detail = (
                f"Indicador `{rule.indicator}`; ventana {rule.window_months} meses, mínimo "
                f"{rule.minimum_changes} cambios previos, subida mínima "
                f"{rule.minimum_rise_percentage_points} puntos porcentuales."
            )
        elif isinstance(rule, SofipoMissingDataRule):
            detail = (
                f"Indicador `{rule.indicator}`; deja de tener categoría con al menos la "
                "mitad de las SOFIPOs con categoría ese mes; avisa una vez por hueco."
            )
        else:
            detail = "Indicadores: " + ", ".join(f"`{x}`" for x in rule.indicators)
            if (
                isinstance(rule, MonthlySummaryRule)
                and rule.icap_reference_percent is not None
            ):
                note = format(rule.icap_note_below_percent.normalize(), "f")
                reference = format(rule.icap_reference_percent.normalize(), "f")
                detail += (
                    f". Nota ICAP por debajo de {note}% (referencia general {reference}%); "
                    "no es aviso."
                )
        rule_rows.append(
            [
                f"`{rule.code}`",
                str(rule.definition_version),
                f"`{rule.lifecycle}`",
                _LABELS.get(rule.code, rule.code),
                _md_escape(detail),
            ]
        )
    lines += _table(["Regla", "Versión", "Ciclo", "Tipo", "Detalle"], rule_rows)
    if summary_note_labels:
        lines += [
            "",
            "### Notas de ICAP en el resumen mensual",
            "Las notas del resumen mensual no son avisos y no se cuentan como avisos.",
            "",
        ]
        lines += _table(
            ["Nota", "Filas del resumen", "Bancos"],
            [
                [
                    _md_escape(summary_note_labels[kind]),
                    str(summary_note_rows[kind]),
                    str(len(summary_note_banks[kind])),
                ]
                for kind in ("below_note", "below_reference")
                if kind in summary_note_labels
            ],
            numeric=(1, 2),
        )
    lines += [
        "",
        "Los valores de `delinquency_ratio` (IMOR) se publican como razón y aquí se muestran "
        "en porcentaje; 0.50 puntos porcentuales equivalen a 0.005 en la razón. Se aplicó la "
        "regla de monto mínimo de `config/analytics.yml` (`minimum_amounts`); un valor oculto "
        "no se alerta, no se compara y no aparece en el resumen mensual.",
        "",
        "**3 instituciones:** el promedio usa meses-institución realmente observados (un sujeto "
        "y un mes con al menos una observación de un indicador usado por las reglas de aviso, "
        "aunque la SOFIPO no tenga valor). Hay "
        f"{sofipo_months} meses-institución de SOFIPOs, {bank_months} de bancos y "
        f"{overall_months} en total; la tasa es avisos / meses-institución, multiplicado por "
        "12 y por 3.",
        "",
        "### Alertas por tipo",
    ]
    kind_rows: list[list[str]] = []
    for kind in _ALL_KINDS:
        kind_alerts = [a for a in alerts if a.alert_kind == kind]
        monthly = [counts[m][kind] for m in months]
        pairs = [(a, s) for a, s in annotated if a.alert_kind == kind]
        kind_rows.append(
            [
                _LABELS[kind],
                str(len(kind_alerts)),
                _format_decimal_es(_median_decimal(monthly)),
                str(max(monthly, default=0)),
                str(sum(1 for v in monthly if v == 0)),
                str(len({a.subject_code for a in kind_alerts})),
                str(sum(1 for _, s in pairs if s == _REVERSED)),
                str(sum(1 for _, s in pairs if s == _PENDING)),
            ]
        )
    kind_rows.append(
        [
            "**Total avisos (sin resumen)**",
            f"**{total}**",
            f"**{_format_decimal_es(_median_decimal(monthly_totals))}**",
            f"**{max(monthly_totals, default=0)}**",
            f"**{sum(1 for v in monthly_totals if v == 0)}**",
            f"**{len(subjects)}**",
            f"**{len(reversed_alerts)}**",
            f"**{sum(1 for _, s in warning_pairs if s == _PENDING)}**",
        ]
    )
    lines += _table(
        [
            "Tipo",
            "Total",
            "Mediana por mes",
            "Máximo en un mes",
            "Meses sin alertas",
            "Instituciones afectadas",
            "Se revirtió en 3 meses",
            _PENDING,
        ],
        kind_rows,
        numeric=(1, 2, 3, 4, 5, 6, 7),
    )
    lines += ["", "### Alertas por tipo y por mes de datos"]
    lines += _table(
        ["Mes", *(_LABELS[k] for k in _WARNING_KINDS), "Total avisos (sin resumen)"],
        [
            [
                format_month_es(m),
                *(str(counts[m][k]) for k in _WARNING_KINDS),
                str(sum(counts[m][k] for k in _WARNING_KINDS)),
            ]
            for m in months
        ],
        numeric=tuple(range(1, len(_WARNING_KINDS) + 2)),
    )
    lines += [
        "",
        "### Reversión en 3 meses",
        "Se revisan los 3 meses siguientes: hay **se revirtió en 3 meses** si NICAP vuelve a la "
        "categoría anterior o mejor; ICAP al nivel o más; IMOR al valor anterior o menos; SOFIPO "
        "vuelve a tener categoría. Si vuelve es **institución que después cerró** si hay cierre "
        "posterior en `config/known_closures.csv`, o **sin cierre documentado (posible ruido)**. "
        "Otros cierres fuera del repositorio pueden exagerar el ruido. Últimos 3 meses: **sin "
        f"tiempo para saber**; resumen: `no aplica`. Detalle en `{output_paths_note}`.",
        "",
    ]
    reversal_rows = []
    for kind in _ALL_KINDS:
        pairs = [(a, s) for a, s in annotated if a.alert_kind == kind]
        reversal_rows.append(
            [
                _LABELS[kind],
                str(sum(1 for a, s in pairs if s == _REVERSED and _closure_after(a, closures))),
                str(sum(1 for a, s in pairs if s == _REVERSED and not _closure_after(a, closures))),
                str(sum(1 for _, s in pairs if s == _NOT_REVERSED)),
                str(sum(1 for _, s in pairs if s == _PENDING)),
                str(sum(1 for _, s in pairs if s == _NOT_APPLICABLE)),
            ]
        )
    lines += _table(
        [
            "Tipo",
            "Se revirtió: institución que después cerró",
            "Se revirtió: sin cierre documentado (posible ruido)",
            "No se revirtió",
            _PENDING,
            "No aplica",
        ],
        reversal_rows,
        numeric=(1, 2, 3, 4, 5),
    )
    lines += [
        "",
        "### Cierres documentados",
        "Solo se listan los cierres de `docs/qa/came-before-closure.md`; otros cierres no "
        "están en el repositorio y el conteo de ruido puede ser mayor al real.",
        "",
    ]
    for closure in closures:
        lines += [
            f"#### {closure.name} (`{closure.subject_code}`): {closure.event}, {closure.date_text}",
            f"Fuente: {closure.source_url}",
        ]
        before = [
            a
            for a in warnings
            if a.subject_code == closure.subject_code and a.period_end < closure.date
        ]
        if not before:
            lines.append("Sin avisos antes del cierre.")
        else:
            lines += _table(
                ["Mes del dato", "Tipo", "Institución", "Valor anterior", "Valor nuevo"],
                [
                    [
                        format_month_es(a.period_end),
                        _LABELS.get(a.alert_kind, a.alert_kind),
                        _md_escape(a.subject_label),
                        *_values_text(a),
                    ]
                    for a in before
                ],
                numeric=(3, 4),
            )
        lines.append("")
    caveat_start = _month_end(2023, 12)
    caveat_end = _month_end(2025, 4)
    caveat_count = sum(1 for alert in missing if caveat_start <= alert.period_end <= caveat_end)
    caveat_word = "aviso" if caveat_count == 1 else "avisos"
    lines += [
        "**Aviso de Acción y Evolución (diciembre de 2023) y de las tablas modificadas:** "
        "La CNBV modificó sus tablas de diciembre de 2023 a abril de 2025 el 6 de noviembre "
        "de 2025, así que lo que un ahorrador podía ver entonces no está probado. "
        f"Afecta a **{caveat_count}** {caveat_word} de dato faltante de SOFIPO con mes del "
        "dato en ese rango.",
        "",
    ]
    lines += ["### Sensibilidad de umbrales (reglas candidatas)", "", "**Nivel ICAP (porcentaje)**"]
    lines += _table(
        ["Nivel ICAP", "Alertas", "Instituciones afectadas", "Se revirtió en 3 meses"],
        [[f"{level}%", str(n), str(i), str(r)] for level, n, i, r in sensitivity_icap],
        numeric=(0, 1, 2, 3),
    )
    lines += ["", "**Subida mínima de IMOR (puntos porcentuales)**"]
    lines += _table(
        ["Subida mínima", "Alertas", "Instituciones afectadas", "Se revirtió en 3 meses"],
        [[str(level), str(n), str(i), str(r)] for level, n, i, r in sensitivity_imor],
        numeric=(0, 1, 2, 3),
    )
    lines += ["", "### Conteos de exclusiones"]
    all_exclusions: Counter[str] = Counter({x.reason: x.count for x in exclusions})
    all_exclusions.update(loader_exclusions)
    explanations = {
        "category_0_undefined": "Categoría `0` sin significado documentado; se excluye.",
        "category_missing": "Observación sin categoría para la regla de categoría.",
        "category_unrecognized": "Categoría distinta de 1 a 4 para la regla.",
        "hidden_low_base": "Oculto por monto mínimo (ADR 0023); no se alerta ni se compara.",
        "not_exact_comparability": "Métrica con comparabilidad distinta de EXACT; excluida.",
        "reader_problem_status": "Estado not_verified o nicap_row_check_failed; no alerta.",
        "missing_public_date": "Fila sin fecha pública en modo fecha pública.",
        "out_of_order_ignored": "Mes viejo que llega después de un mes más nuevo.",
        "excluded_subject_code": (
            "Código de sujeto excluido por configuración (agregado, no institución); "
            "se quita antes de reglas y resúmenes."
        ),
    }
    if all_exclusions:
        lines += _table(
            ["Motivo", "Conteo", "Explicación"],
            [
                [f"`{r}`", str(n), _md_escape(explanations.get(r, ""))]
                for r, n in sorted(all_exclusions.items())
            ],
            numeric=(1,),
        )
    else:
        lines.append("Sin exclusiones registradas.")
    lines += ["", "## Sección CAME: qué se habría sabido por fecha pública"]
    if came_items is None:
        lines.append(
            "No se proporcionó un archivo de fechas públicas "
            "(`--public-dates`), así que no se evalúa esta sección."
        )
        return "\n".join(lines) + "\n"
    lines += [
        "Esta sección usa los valores de CAME de `config/came_public_dates.csv` "
        "(`docs/qa/came-before-closure.md`): todas con fecha impresa o, en dos casos, inferida "
        "(enero y diciembre de 2024). Para esos dos casos se usa la fecha inferida anterior "
        "(11 de abril de 2024 y 23 de abril de 2025) porque la versión que existía entonces "
        "fue reemplazada después solo por otra empresa y un aviso impreso posterior no prueba "
        "la fecha anterior; el valor pudo haber sido público antes. Un mes viejo que llega "
        "después de uno más nuevo se ignora.",
        "",
    ]
    came_by_month = {item.month_end: item for item in came_items}
    came_rows: list[list[str]] = []
    for alert in came_public:
        item = came_by_month.get(alert.period_end)
        public_on = alert.public_on
        days_text = "—"
        if public_on is not None:
            days = (_CAME_CLOSURE - public_on).days
            days_text = f"{days} días" if days >= 0 else f"{-days} días después"
        note = (
            ""
            if item is None
            else (f"{item.date_status}: {item.note}" if item.note else item.date_status)
        )
        came_rows.append(
            [
                public_on.isoformat() if public_on else "—",
                format_month_es(alert.period_end),
                f"{alert.new_category or ''} (antes {alert.previous_category or ''})",
                "" if item is None else str(item.nicap_percent),
                f"`{alert.rule_code}` v{alert.rule_version}: {_md_escape(alert.text)}",
                days_text,
                _md_escape(note),
            ]
        )
    if not came_rows:
        came_rows.append(["—", "—", "—", "—", "Sin avisos con las reglas candidatas", "—", "—"])
    lines += _table(
        [
            "Fecha pública",
            "Mes del dato",
            "Categoría",
            "NICAP",
            "Alerta que se habría enviado",
            "Días antes del 13/06/2025",
            "Nota de fecha",
        ],
        came_rows,
        numeric=(3, 5),
    )
    lines += [
        "",
        "Lectura CAME: el 11 de abril de 2024 se conoce la primera categoría (2, enero 2024), "
        "pero la regla necesita una anterior ya pública; no avisa ese día. Luego avisa cuando "
        "empeora: agosto 2024 (1 a 2), octubre 2024 (1 a 2) y diciembre 2024 (2 a 4).",
        "",
        "La regla `sofipo_missing_data` habría avisado en enero de 2025 según el mes del dato; "
        "eso depende de lo que la CNBV mostraba entonces, que no está probado: las tablas "
        "cambiaron el 6 de noviembre de 2025 y las versiones viejas no se conservan.",
        "",
    ]
    ignored = next((x.count for x in came_exclusions if x.reason == "out_of_order_ignored"), 0)
    missing_dates = next((x.count for x in came_exclusions if x.reason == "missing_public_date"), 0)
    lines += [
        f"Valores ignorados por llegar con un mes más viejo que el ya público: **{ignored}**. "
        f"Valores sin fecha pública excluidos: **{missing_dates}**. La cronología completa "
        "está en `config/came_public_dates.csv`.",
    ]
    return "\n".join(lines) + "\n"


def _sensitivity(
    observations: Sequence[SaverObservation],
    rules: Sequence[SaverAlertRule],
    minimum_bases: Sequence[MinimumBaseRule],
    max_month: date,
    excluded_subject_codes: Sequence[str] = (),
) -> tuple[list[tuple[Decimal, int, int, int]], list[tuple[Decimal, int, int, int]]]:
    def measure(
        selected: list[SaverAlert], modified: Sequence[SaverAlertRule], level: Decimal
    ) -> tuple[Decimal, int, int, int]:
        annotated = _annotate_reversals(
            selected,
            modified,
            observations,
            minimum_bases,
            max_month,
            excluded_subject_codes,
        )
        return (
            level,
            len(selected),
            len({a.subject_code for a in selected}),
            sum(1 for _, s in annotated if s == _REVERSED),
        )

    icap: list[tuple[Decimal, int, int, int]] = []
    for text in ("10.5", "11", "12", "13"):
        level = Decimal(text)
        mod = tuple(
            replace(r, minimum_percent=level) if isinstance(r, IcapBelowMinimumRule) else r
            for r in rules
        )
        result = evaluate_saver_alerts(
            observations,
            mod,
            mode="data_month",
            backtest=True,
            minimum_bases=minimum_bases,
            excluded_subject_codes=excluded_subject_codes,
        )
        icap.append(
            measure([a for a in result.alerts if a.alert_kind == "icap_below_minimum"], mod, level)
        )
    imor: list[tuple[Decimal, int, int, int]] = []
    for text in ("0.25", "0.5", "1.0"):
        level = Decimal(text)
        mod = tuple(
            replace(r, minimum_rise_percentage_points=level)
            if isinstance(r, UnusualDelinquencyRiseRule)
            else r
            for r in rules
        )
        result = evaluate_saver_alerts(
            observations,
            mod,
            mode="data_month",
            backtest=True,
            minimum_bases=minimum_bases,
            excluded_subject_codes=excluded_subject_codes,
        )
        imor.append(
            measure(
                [a for a in result.alerts if a.alert_kind == "unusual_delinquency_rise"], mod, level
            )
        )
    return icap, imor


def run_saver_backtest(
    *,
    indicators_path: Path,
    metrics_path: Path,
    output_dir: Path,
    config_dir: Path = Path("config"),
    public_dates_path: Path | None = None,
) -> SaverBacktestResult:
    saver_doc = load_saver_alerts_document(config_dir / "saver_alerts.yml")
    analytics_doc = load_analytics_document(config_dir / "analytics.yml")
    rules = saver_domain_rules(saver_doc)
    excluded_subject_codes = saver_doc.excluded_subject_codes
    minimum_bases = tuple(i.rule for i in minimum_base_configs(analytics_doc))
    observations, loader_exclusions = load_observations(
        indicators_path, metrics_path, saver_doc, analytics_doc
    )
    evaluation = evaluate_saver_alerts(
        observations,
        rules,
        mode="data_month",
        backtest=True,
        minimum_bases=minimum_bases,
        excluded_subject_codes=excluded_subject_codes,
    )
    max_month = max(i.period_end for i in observations)
    annotated = _annotate_reversals(
        evaluation.alerts,
        rules,
        observations,
        minimum_bases,
        max_month,
        excluded_subject_codes,
    )
    sens_icap, sens_imor = _sensitivity(
        observations,
        rules,
        minimum_bases,
        max_month,
        excluded_subject_codes,
    )
    closures_file = config_dir / "known_closures.csv"
    closures = load_known_closures(closures_file) if closures_file.is_file() else ()
    if public_dates_path is None:
        candidate = config_dir / "came_public_dates.csv"
        public_dates_path = candidate if candidate.is_file() else None
    came_items: tuple[CamePublicDate, ...] | None = None
    came_alerts: tuple[SaverAlert, ...] = ()
    came_exclusions: list[SaverExclusion] = []
    if public_dates_path is not None:
        came_items, loader_exc = load_came_public_dates(public_dates_path)
        came_obs, obs_exc = came_observations(came_items)
        came_rules = tuple(
            r
            for r in rules
            if isinstance(r, NicapCategoryDropRule) and r.indicator == "sofipo_nicap"
        )
        combined: Counter[str] = Counter(loader_exc)
        combined.update(obs_exc)
        if came_obs and came_rules:
            result = evaluate_saver_alerts(
                came_obs,
                came_rules,
                mode="public_date",
                backtest=True,
                excluded_subject_codes=excluded_subject_codes,
            )
            came_alerts = result.alerts
            combined.update({x.reason: x.count for x in result.exclusions})
        came_exclusions = [SaverExclusion(r, n) for r, n in sorted(combined.items()) if n > 0]
    output_dir.mkdir(parents=True, exist_ok=True)
    alerts_path, report_path = output_dir / "alerts.csv", output_dir / "report.md"
    _write_alerts_csv(alerts_path, annotated)
    report = _build_report(
        annotated=annotated,
        exclusions=evaluation.exclusions,
        loader_exclusions=loader_exclusions,
        rules=rules,
        observations=observations,
        minimum_bases=minimum_bases,
        sensitivity_icap=sens_icap,
        sensitivity_imor=sens_imor,
        came_items=came_items,
        came_alerts=came_alerts,
        came_exclusions=came_exclusions,
        closures=closures,
        excluded_subject_codes=excluded_subject_codes,
        output_paths_note=alerts_path.name,
    )
    report_path.write_text(report, encoding="utf-8")
    return SaverBacktestResult(
        alerts_path,
        report_path,
        len(evaluation.alerts),
        sum(1 for a in evaluation.alerts if a.alert_kind != "monthly_summary"),
    )
