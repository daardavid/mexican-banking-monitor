"""Pure alert evaluation for savers over official indicators and bank metrics."""

from __future__ import annotations

import calendar
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
from typing import Literal

type SaverAlertMode = Literal["data_month", "public_date"]
type SaverLifecycle = Literal["draft", "active", "review_required", "retired"]
_MONTHS = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)
_VALID_CATEGORIES = frozenset({"1", "2", "3", "4"})
_PRECISION = 60
_REVIEW = "Es un dato para revisar: por sí solo no dice qué va a pasar."
_SUPERSCRIPTS = "\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079"
_SPACE_RE = re.compile(r"\s+")
_FOOTNOTE_RE = re.compile(
    r"(?:\s*(?:\*+|(?:[0-9]+|[" + _SUPERSCRIPTS + r"]+)\s*/\s*[0-9]*"
    r"|/[0-9]+|[" + _SUPERSCRIPTS + r"]+))+\s*$"
)


class SaverAlertRuleError(ValueError):
    """Raised when a saver alert rule is not allowed to run."""


def clean_subject_label(label: str) -> str:
    cleaned = _SPACE_RE.sub(" ", label).strip()
    return _SPACE_RE.sub(" ", _FOOTNOTE_RE.sub("", cleaned)).strip()


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def format_month_es(period_end: date) -> str:
    return f"{_MONTHS[period_end.month - 1]} de {period_end.year}"


def _previous_month_end(period_end: date) -> date:
    year, month = (
        (period_end.year - 1, 12)
        if period_end.month == 1
        else (period_end.year, period_end.month - 1)
    )
    return _month_end(year, month)


def _add_months(period_end: date, months: int) -> date:
    year, month_zero = divmod(period_end.year * 12 + period_end.month - 1 + months, 12)
    return _month_end(year, month_zero + 1)


def _normalize_category(value: str | None) -> str | None:
    cleaned = (value or "").strip()
    return cleaned.upper() or None


def _format_decimal(value: Decimal, places: int = 2) -> str:
    with localcontext() as context:
        context.prec = _PRECISION
        quantum = Decimal(1).scaleb(-places)
        return f"{value.quantize(quantum, rounding=ROUND_HALF_EVEN):,f}"


def _format_percent(value: Decimal) -> str:
    return f"{_format_decimal(value)}%"


def _format_plain_decimal(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _format_fraction(value: Fraction, places: int = 2) -> str:
    with localcontext() as context:
        context.prec = _PRECISION
        number = Decimal(value.numerator) / Decimal(value.denominator)
        quantum = Decimal(1).scaleb(-places)
        return f"{number.quantize(quantum, rounding=ROUND_HALF_EVEN):,f}"


def _category_reason(value: str | None, valid: frozenset[str]) -> str | None:
    category = _normalize_category(value)
    if category in valid:
        return None
    if category == "0":
        return "category_0_undefined"
    return "category_unrecognized" if category else "category_missing"


@dataclass(frozen=True, slots=True)
class SaverObservation:
    indicator: str
    subject_code: str
    subject_label: str
    period_end: date
    value: Decimal | None
    category: str | None
    source: str
    public_on: date | None = None
    base_amount: Decimal | None = None
    base_unit: str | None = None
    verification_status: str | None = None
    status_reason: str | None = None


@dataclass(frozen=True, slots=True)
class MinimumBaseRule:
    indicator: str
    minimum_amount: Decimal
    unit_code: str
    base_divisor: int = 1


@dataclass(frozen=True, slots=True)
class NicapCategoryDropRule:
    code: str
    definition_version: int
    indicator: str
    valid_categories: tuple[str, ...] = ("1", "2", "3", "4")
    lifecycle: SaverLifecycle = "draft"


@dataclass(frozen=True, slots=True)
class IcapBelowMinimumRule:
    code: str
    definition_version: int
    indicator: str
    minimum_percent: Decimal = Decimal("10.5")
    lifecycle: SaverLifecycle = "draft"


@dataclass(frozen=True, slots=True)
class UnusualDelinquencyRiseRule:
    code: str
    definition_version: int
    indicator: str
    window_months: int = 36
    minimum_changes: int = 12
    minimum_rise_percentage_points: Decimal = Decimal("0.50")
    lifecycle: SaverLifecycle = "draft"


@dataclass(frozen=True, slots=True)
class SofipoMissingDataRule:
    code: str
    definition_version: int
    indicator: str
    lifecycle: SaverLifecycle = "draft"


@dataclass(frozen=True, slots=True)
class MonthlySummaryRule:
    code: str
    definition_version: int
    indicators: tuple[str, ...]
    icap_note_below_percent: Decimal
    icap_reference_percent: Decimal | None = None
    lifecycle: SaverLifecycle = "draft"


type SaverAlertRule = (
    NicapCategoryDropRule
    | IcapBelowMinimumRule
    | UnusualDelinquencyRiseRule
    | SofipoMissingDataRule
    | MonthlySummaryRule
)


@dataclass(frozen=True, slots=True)
class SaverAlert:
    alert_kind: str
    rule_code: str
    rule_version: int
    indicator: str
    subject_code: str
    subject_label: str
    period_end: date
    previous_value: Decimal | None
    previous_period: date | None
    new_value: Decimal | None
    source: str
    text: str
    public_on: date | None = None
    previous_category: str | None = None
    new_category: str | None = None
    change: Decimal | None = None


@dataclass(frozen=True, slots=True)
class SaverExclusion:
    reason: str
    count: int


@dataclass(frozen=True, slots=True)
class SaverEvaluationResult:
    alerts: tuple[SaverAlert, ...]
    exclusions: tuple[SaverExclusion, ...]

    def exclusion_count(self, reason: str) -> int:
        return next((item.count for item in self.exclusions if item.reason == reason), 0)


def observation_is_visible(
    observation: SaverObservation, minimum_bases: Sequence[MinimumBaseRule] = ()
) -> bool:
    for rule in minimum_bases:
        if rule.indicator != observation.indicator:
            continue
        if observation.base_amount is None:
            raise ValueError(f"missing base_amount for {observation.indicator}")
        if observation.base_unit != rule.unit_code:
            raise ValueError(f"base_unit must be {rule.unit_code}")
        if observation.base_amount < rule.minimum_amount * rule.base_divisor:
            return False
    return True


def _validate_rule_runnable(rule: SaverAlertRule, *, backtest: bool) -> None:
    if rule.lifecycle == "draft" and not backtest:
        raise SaverAlertRuleError(
            f"draft rule {rule.code} v{rule.definition_version} requires backtest mode"
        )
    if rule.lifecycle not in ("draft", "active"):
        raise SaverAlertRuleError(f"rule {rule.code} has non-runnable lifecycle {rule.lifecycle}")


def _format_indicator_value(indicator: str, value: Decimal) -> str:
    if indicator == "sofipo_nicap" and value > Decimal(1000):
        return "más de 1,000%"
    if indicator == "sofipo_nicap" and value < Decimal(-1000):
        return "menos de -1,000%"
    if indicator == "delinquency_ratio":
        with localcontext() as context:
            context.prec = _PRECISION
            return _format_percent(value * Decimal(100))
    return _format_percent(value)


def _label(observation: SaverObservation) -> str:
    return clean_subject_label(observation.subject_label)


def _source_tail(source: str) -> str:
    return f"{_REVIEW} Fuente: {source.strip().rstrip('.')}."


def _alert(
    rule: SaverAlertRule,
    kind: str,
    observation: SaverObservation,
    text: str,
    *,
    previous_value: Decimal | None,
    previous_period: date | None,
    new_value: Decimal | None,
    previous_category: str | None = None,
    new_category: str | None = None,
    change: Decimal | None = None,
    warning: bool = True,
) -> SaverAlert:
    return SaverAlert(
        alert_kind=kind,
        rule_code=rule.code,
        rule_version=rule.definition_version,
        indicator=observation.indicator,
        subject_code=observation.subject_code,
        subject_label=_label(observation),
        period_end=observation.period_end,
        previous_value=previous_value,
        previous_period=previous_period,
        new_value=new_value,
        source=observation.source,
        text=f"{text} {_source_tail(observation.source)}" if warning else text,
        public_on=observation.public_on,
        previous_category=previous_category,
        new_category=new_category,
        change=change,
    )


def _category_alert(
    rule: NicapCategoryDropRule,
    observation: SaverObservation,
    previous_category: str,
    previous_period: date,
    new_category: str,
) -> SaverAlert:
    nicap_text = (
        f" Su NICAP fue {_format_indicator_value(rule.indicator, observation.value)}."
        if observation.value is not None
        else ""
    )
    text = (
        f"{_label(observation)}: la categoría NICAP de esta SOFIPO empeoró de "
        f"{previous_category} a {new_category} en {format_month_es(observation.period_end)} "
        f"(la categoría anterior es de {format_month_es(previous_period)}). La categoría "
        "NICAP compara su capital con el mínimo que pide la ley: 1 es la mejor y 4 la peor."
        f"{nicap_text}"
    )
    return _alert(
        rule,
        "nicap_category_drop",
        observation,
        text,
        previous_value=Decimal(previous_category),
        previous_period=previous_period,
        new_value=Decimal(new_category),
        previous_category=previous_category,
        new_category=new_category,
    )


def _icap_alert(
    rule: IcapBelowMinimumRule,
    observation: SaverObservation,
    previous_value: Decimal,
    previous_period: date,
) -> SaverAlert:
    assert observation.value is not None
    reference = _format_plain_decimal(rule.minimum_percent)
    text = (
        f"{_label(observation)}: su ICAP bajó a {_format_percent(observation.value)} en "
        f"{format_month_es(observation.period_end)}, desde {_format_percent(previous_value)} "
        f"en {format_month_es(previous_period)}. El ICAP mide cuánto capital propio tiene el "
        "banco frente al riesgo de lo que presta e invierte. Quedó por debajo de la "
        f"referencia general de {reference}%; a los bancos más grandes se les pide más."
    )
    with localcontext() as context:
        context.prec = _PRECISION
        change = observation.value - previous_value
    return _alert(
        rule,
        "icap_below_minimum",
        observation,
        text,
        previous_value=previous_value,
        previous_period=previous_period,
        new_value=observation.value,
        change=change,
    )


def _delinquency_alert(
    rule: UnusualDelinquencyRiseRule,
    observation: SaverObservation,
    previous_value: Decimal,
    previous_period: date,
    current_change: Fraction,
) -> SaverAlert:
    assert observation.value is not None
    with localcontext() as context:
        context.prec = _PRECISION
        new_percent = observation.value * Decimal(100)
        previous_percent = previous_value * Decimal(100)
        change_decimal = Decimal(current_change.numerator) / Decimal(current_change.denominator)
    text = (
        f"{_label(observation)}: su índice de morosidad (IMOR: la parte de los préstamos "
        f"con pagos atrasados) subió {_format_fraction(current_change * 100)} puntos "
        f"porcentuales en {format_month_es(observation.period_end)}, de "
        f"{_format_percent(previous_percent)} en {format_month_es(previous_period)} a "
        f"{_format_percent(new_percent)}. Es su mayor subida mensual entre los meses "
        f"que se pueden comparar, hasta {rule.window_months} meses atrás."
    )
    return _alert(
        rule,
        "unusual_delinquency_rise",
        observation,
        text,
        previous_value=previous_value,
        previous_period=previous_period,
        new_value=observation.value,
        change=change_decimal,
    )


def _missing_alert(
    rule: SofipoMissingDataRule,
    subject_code: str,
    month: date,
    last: SaverObservation,
    missing: SaverObservation | None,
) -> SaverAlert:
    label = _label(missing if missing is not None else last)
    last_category = _normalize_category(last.category) or ""
    last_text = (
        f"categoría {last_category}, {_format_indicator_value(rule.indicator, last.value)}"
        if last.value is not None
        else f"categoría {last_category}"
    )
    source = missing.source if missing is not None else last.source
    # A subject that left the table is a different fact from a row without a level: it may have
    # changed its licence or merged, and the data does not say which.
    fact = (
        f"la CNBV no muestra su nivel de capital de {format_month_es(month)}."
        if missing is not None
        else f"ya no aparece en la tabla de SOFIPOs de la CNBV de {format_month_es(month)}. Puede "
        "ser porque cambió de licencia, se fusionó o dejó de operar; el dato no dice cuál."
    )
    tail = _source_tail(source)
    if missing is None:
        tail = tail.replace("Fuente:", "Fuente del último nivel:")
    text = (
        f"{label}: {fact} "
        f"El último nivel fue {last_text} en {format_month_es(last.period_end)}. {tail}"
    )
    return SaverAlert(
        alert_kind="sofipo_missing_data",
        rule_code=rule.code,
        rule_version=rule.definition_version,
        indicator=rule.indicator,
        subject_code=subject_code,
        subject_label=label,
        period_end=month,
        previous_value=last.value,
        previous_period=last.period_end,
        new_value=None,
        source=source,
        text=text,
        public_on=missing.public_on if missing is not None else None,
        previous_category=last_category or None,
        new_category=None,
    )


def summary_icap_notes(
    rule: MonthlySummaryRule,
) -> dict[str, str]:
    if rule.icap_reference_percent is None:
        return {}
    reference = _format_plain_decimal(rule.icap_reference_percent)
    note_level = _format_plain_decimal(rule.icap_note_below_percent)
    return {
        "below_note": (
            f"Está por debajo de {note_level}%, cerca de la referencia general de "
            f"{reference}%."
        ),
        "below_reference": f"Está por debajo de la referencia general de {reference}%.",
    }


def summary_icap_note_kind(rule: MonthlySummaryRule, value: Decimal) -> str | None:
    if rule.icap_reference_percent is None:
        return None
    if value < rule.icap_reference_percent:
        return "below_reference"
    if value < rule.icap_note_below_percent:
        return "below_note"
    return None


def _summary_alert(
    rule: MonthlySummaryRule,
    observation: SaverObservation,
    previous: SaverObservation | None,
) -> SaverAlert:
    assert observation.value is not None
    names = {"bank_icap": "ICAP", "sofipo_nicap": "NICAP", "delinquency_ratio": "IMOR"}
    name = names.get(observation.indicator, observation.indicator.replace("_", " "))
    new_text = _format_indicator_value(observation.indicator, observation.value)
    head = f"{_label(observation)}: en {format_month_es(observation.period_end)} su {name} "
    if previous is None:
        text = f"{head}fue {new_text}. No hay un valor anterior disponible."
    else:
        assert previous.value is not None
        previous_text = _format_indicator_value(observation.indicator, previous.value)
        text = (
            f"{head}fue {new_text}. Antes fue {previous_text} en "
            f"{format_month_es(previous.period_end)}."
        )
    if observation.indicator == "bank_icap":
        note_kind = summary_icap_note_kind(rule, observation.value)
        if note_kind is not None:
            text = f"{text} {summary_icap_notes(rule)[note_kind]}"
    is_nicap = observation.indicator == "sofipo_nicap"
    category = _normalize_category(observation.category) if is_nicap else None
    if category in _VALID_CATEGORIES:
        text = f"{text} Categoría NICAP: {category}."
    previous_category = (
        _normalize_category(previous.category) if previous is not None and is_nicap else None
    )
    return _alert(
        rule,
        "monthly_summary",
        observation,
        text,
        previous_value=None if previous is None else previous.value,
        previous_period=None if previous is None else previous.period_end,
        new_value=observation.value,
        previous_category=previous_category,
        new_category=category if category in _VALID_CATEGORIES else None,
        warning=False,
    )


def _event_key(observation: SaverObservation) -> tuple[date, date, str, str]:
    return (
        observation.public_on or observation.period_end,
        observation.period_end,
        observation.subject_code,
        observation.source,
    )


def _events(observations: Sequence[SaverObservation], indicator: str) -> list[SaverObservation]:
    return sorted((o for o in observations if o.indicator == indicator), key=_event_key)


def _is_reader_problem(observation: SaverObservation) -> bool:
    reason = (observation.status_reason or "").strip().lower()
    status = (observation.verification_status or "").strip().lower()
    return reason == "nicap_row_check_failed" or status == "not_verified"


def _evaluate_delinquency_changes(
    series: Mapping[date, SaverObservation],
    rule: UnusualDelinquencyRiseRule,
) -> tuple[SaverObservation, SaverObservation, Fraction] | None:
    target_period = max(series)
    previous = series.get(_previous_month_end(target_period))
    current = series[target_period]
    if previous is None or current.value is None or previous.value is None:
        return None
    current_change = Fraction(current.value) - Fraction(previous.value)
    if current_change <= 0 or current_change < Fraction(rule.minimum_rise_percentage_points) / 100:
        return None
    window_start = _add_months(target_period, -rule.window_months)
    earlier_changes: list[Fraction] = []
    for period in sorted(series):
        if period < window_start or period > previous.period_end:
            continue
        earlier_previous = series.get(_previous_month_end(period))
        earlier = series[period]
        if earlier_previous is None or earlier.value is None or earlier_previous.value is None:
            continue
        earlier_changes.append(Fraction(earlier.value) - Fraction(earlier_previous.value))
    if len(earlier_changes) < rule.minimum_changes or current_change <= max(earlier_changes):
        return None
    return previous, current, current_change


def _evaluate_category(
    rule: NicapCategoryDropRule, observations: Sequence[SaverObservation], counts: Counter[str]
) -> list[SaverAlert]:
    valid = frozenset(rule.valid_categories)
    last: dict[str, tuple[str, date]] = {}
    alerts: list[SaverAlert] = []
    for event in _events(observations, rule.indicator):
        if _is_reader_problem(event):
            continue
        category = _normalize_category(event.category)
        if category not in valid:
            continue
        previous = last.get(event.subject_code)
        if previous is not None and event.period_end <= previous[1]:
            counts["out_of_order_ignored"] += 1
            continue
        if previous is not None and int(category) > int(previous[0]):
            alerts.append(_category_alert(rule, event, previous[0], previous[1], category))
        last[event.subject_code] = (category, event.period_end)
    return alerts


def _evaluate_icap(
    rule: IcapBelowMinimumRule, observations: Sequence[SaverObservation], counts: Counter[str]
) -> list[SaverAlert]:
    previous_by_subject: dict[str, SaverObservation] = {}
    alerts: list[SaverAlert] = []
    for event in _events(observations, rule.indicator):
        if event.value is None:
            continue
        previous = previous_by_subject.get(event.subject_code)
        if previous is not None and event.period_end <= previous.period_end:
            counts["out_of_order_ignored"] += 1
            continue
        if (
            previous is not None
            and previous.value is not None
            and previous.value >= rule.minimum_percent
            and event.value < rule.minimum_percent
        ):
            alerts.append(_icap_alert(rule, event, previous.value, previous.period_end))
        previous_by_subject[event.subject_code] = event
    return alerts


def _evaluate_delinquency(
    rule: UnusualDelinquencyRiseRule,
    observations: Sequence[SaverObservation],
    counts: Counter[str],
) -> list[SaverAlert]:
    series_by_subject: dict[str, dict[date, SaverObservation]] = defaultdict(dict)
    newest: dict[str, date] = {}
    alerts: list[SaverAlert] = []
    for event in _events(observations, rule.indicator):
        if event.value is None:
            continue
        last_period = newest.get(event.subject_code)
        if last_period is not None and event.period_end <= last_period:
            counts["out_of_order_ignored"] += 1
            continue
        series = series_by_subject[event.subject_code]
        series[event.period_end] = event
        newest[event.subject_code] = event.period_end
        evaluated = _evaluate_delinquency_changes(series, rule)
        if evaluated is not None:
            previous, current, change = evaluated
            assert previous.value is not None
            alerts.append(
                _delinquency_alert(rule, current, previous.value, previous.period_end, change)
            )
    return alerts


def _evaluate_missing_data(
    rule: SofipoMissingDataRule, observations: Sequence[SaverObservation], counts: Counter[str]
) -> list[SaverAlert]:
    reader_months: dict[str, set[date]] = defaultdict(set)
    accepted: dict[str, dict[date, SaverObservation]] = defaultdict(dict)
    newest: dict[str, date] = {}
    for event in _events(observations, rule.indicator):
        if _is_reader_problem(event):
            reader_months[event.subject_code].add(event.period_end)
            continue
        last_period = newest.get(event.subject_code)
        if last_period is not None and event.period_end <= last_period:
            counts["out_of_order_ignored"] += 1
            continue
        accepted[event.subject_code][event.period_end] = event
        newest[event.subject_code] = event.period_end
    months = sorted({month for series in accepted.values() for month in series})
    totals: Counter[date] = Counter()
    valid_totals: Counter[date] = Counter()
    for series in accepted.values():
        for month, item in series.items():
            totals[month] += 1
            if _normalize_category(item.category) in _VALID_CATEGORIES:
                valid_totals[month] += 1
    share_ok = {month: valid_totals[month] * 2 >= totals[month] > 0 for month in months}
    alerts: list[SaverAlert] = []
    for subject_code in sorted(accepted):
        series = accepted[subject_code]
        reader_set = reader_months.get(subject_code, set())
        last_valid: SaverObservation | None = None
        had_valid = False
        for month in months:
            if month < min(series) or month in reader_set:
                continue
            current = series.get(month)
            if current is not None and _normalize_category(current.category) in _VALID_CATEGORIES:
                last_valid, had_valid = current, True
                continue
            if had_valid and last_valid is not None and share_ok[month]:
                alerts.append(_missing_alert(rule, subject_code, month, last_valid, current))
            had_valid = False
    return alerts


def _evaluate_summary(
    rule: MonthlySummaryRule, observations: Sequence[SaverObservation], counts: Counter[str]
) -> list[SaverAlert]:
    alerts: list[SaverAlert] = []
    for indicator in rule.indicators:
        previous_by_subject: dict[str, SaverObservation] = {}
        for event in _events(observations, indicator):
            if event.value is None:
                continue
            previous = previous_by_subject.get(event.subject_code)
            if previous is not None and event.period_end <= previous.period_end:
                counts["out_of_order_ignored"] += 1
                continue
            alerts.append(_summary_alert(rule, event, previous))
            previous_by_subject[event.subject_code] = event
    return alerts


def evaluate_saver_alerts(
    observations: Sequence[SaverObservation],
    rules: Sequence[SaverAlertRule],
    *,
    mode: SaverAlertMode = "data_month",
    backtest: bool = False,
    minimum_bases: Sequence[MinimumBaseRule] = (),
    excluded_subject_codes: Sequence[str] = (),
) -> SaverEvaluationResult:
    if mode not in ("data_month", "public_date"):
        raise ValueError("mode must be data_month or public_date")
    rule_codes = [rule.code for rule in rules]
    if len(rule_codes) != len(set(rule_codes)):
        raise ValueError("duplicate saver alert rule code")
    for rule in rules:
        _validate_rule_runnable(rule, backtest=backtest)
    keys = [(item.indicator, item.subject_code, item.period_end) for item in observations]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate observation")
    counts: Counter[str] = Counter()
    excluded = frozenset(excluded_subject_codes)
    visible: list[SaverObservation] = []
    for item in observations:
        if item.subject_code in excluded:
            counts["excluded_subject_code"] += 1
        elif observation_is_visible(item, minimum_bases):
            visible.append(item)
            if _is_reader_problem(item):
                counts["reader_problem_status"] += 1
        else:
            counts["hidden_low_base"] += 1
    category_rules = [rule for rule in rules if isinstance(rule, NicapCategoryDropRule)]
    if category_rules:
        indicators = {rule.indicator for rule in category_rules}
        valid = frozenset(cat for rule in category_rules for cat in rule.valid_categories)
        for item in visible:
            if item.indicator in indicators and not _is_reader_problem(item):
                reason = _category_reason(item.category, valid)
                if reason is not None:
                    counts[reason] += 1
    if mode == "public_date":
        evaluated: list[SaverObservation] = []
        for item in visible:
            if item.public_on is None:
                counts["missing_public_date"] += 1
            else:
                evaluated.append(item)
    else:
        evaluated = visible
    alerts: list[SaverAlert] = []
    for rule in rules:
        if isinstance(rule, NicapCategoryDropRule):
            alerts.extend(_evaluate_category(rule, evaluated, counts))
        elif isinstance(rule, IcapBelowMinimumRule):
            alerts.extend(_evaluate_icap(rule, evaluated, counts))
        elif isinstance(rule, UnusualDelinquencyRiseRule):
            alerts.extend(_evaluate_delinquency(rule, evaluated, counts))
        elif isinstance(rule, SofipoMissingDataRule):
            alerts.extend(_evaluate_missing_data(rule, evaluated, counts))
        else:
            alerts.extend(_evaluate_summary(rule, evaluated, counts))
    if mode == "public_date":
        alerts.sort(
            key=lambda item: (
                item.public_on or date.min,
                item.period_end,
                item.rule_code,
                item.subject_code,
                item.indicator,
            )
        )
    else:
        alerts.sort(
            key=lambda item: (
                item.period_end,
                item.rule_code,
                item.subject_code,
                item.indicator,
            )
        )
    exclusions = tuple(
        SaverExclusion(reason=reason, count=count)
        for reason, count in sorted(counts.items())
        if count > 0
    )
    return SaverEvaluationResult(alerts=tuple(alerts), exclusions=exclusions)
