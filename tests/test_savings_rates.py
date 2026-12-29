from __future__ import annotations

import time
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest
import yaml

from mx_bank_monitor.config import ConfigValidationError, load_savings_rates_document
from mx_bank_monitor.config.savings_models import (
    SavingsCompounding,
    SavingsCrossCheck,
    SavingsDiscoverLink,
    SavingsInstitution,
    SavingsInstitutionKind,
    SavingsProduct,
    SavingsRateKind,
    SavingsRatesDocument,
    SavingsSourceFormat,
    parse_spanish_date,
)
from mx_bank_monitor.domain.savings_rates import (
    FetchedPage,
    PageFailure,
    ProductHistory,
    PublishedValue,
    SavingsRateStatus,
    SavingsReasonCode,
    SavingsState,
    change_is_large,
    check_gat,
    check_plausible,
    context_fingerprint_for_passage,
    evaluate_product,
    extract_pattern,
    extract_validity,
    implied_gat_nominal,
    implied_inflation,
    is_official_url,
    parse_previous_state,
    resolve_discover_link,
    skeleton_text,
    state_to_dict,
    visible_text_from_html,
)

READING_DATE = date(2026, 12, 27)
PRIMARY_PATTERN = (
    r"Cuenta Digital a la vista sin plazo retira cuando quieras Tasa anual "
    r"(?P<rate>[0-9]{1,3}(?:\.[0-9]{1,2})?)% "
    r"GAT nominal (?P<gat_nominal>-?[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
    r"GAT real (?P<gat_real>-?[0-9]{1,2}(?:\.[0-9]{1,2})?)%"
)
VALID_PATTERN = r"Vigencia hasta (?P<valid_until>[0-9]{4}-[0-9]{2}-[0-9]{2})"
NO_GAT_PATTERN = (
    r"Cuenta Digital a la vista sin plazo retira cuando quieras Tasa anual "
    r"(?P<rate>[0-9]{1,3}(?:\.[0-9]{1,2})?)%"
)
CROSS_PATTERN = (
    r"Confirmacion independiente Cuenta Digital Tasa anual "
    r"(?P<rate>[0-9]{1,3}(?:\.[0-9]{1,2})?)%"
)


def _page_text(
    rate: str = "7.50",
    gat_nominal: str = "7.76",
    gat_real: str = "3.84",
    valid_until: str = "2027-01-15",
) -> str:
    return (
        "Cuenta Digital a la vista sin plazo retira cuando quieras "
        f"Tasa anual {rate}% GAT nominal {gat_nominal}% GAT real {gat_real}% "
        f"Vigencia hasta {valid_until}. Derechos reservados."
    )


def _no_gat_text(rate: str = "7.50") -> str:
    return f"Cuenta Digital a la vista sin plazo retira cuando quieras Tasa anual {rate}%."


def _page(
    text: str,
    *,
    url: str = "https://bank.test/page",
    final_url: str | None = None,
    sha: str = "a" * 64,
    links: tuple[str, ...] = (),
) -> FetchedPage:
    return FetchedPage(
        requested_url=url,
        final_url=final_url or url,
        text=text,
        sha256=sha,
        links=links,
    )


def _institution(
    *,
    link_only: bool = False,
    link_only_reason: str | None = None,
) -> SavingsInstitution:
    return SavingsInstitution(
        id="bank_uno",
        name="Banco Uno",
        kind=SavingsInstitutionKind.BANCO,
        official_domains=("bank.test",),
        public_url="https://bank.test/",
        link_only=link_only,
        link_only_reason=link_only_reason,
    )


def _passage_fingerprint(
    text: str, pattern: str, guard_until: str | None = None
) -> str:
    value = context_fingerprint_for_passage(text, pattern, guard_until)
    assert value is not None
    return value


def _context_fingerprints_for(
    data: dict[str, object],
    page_text: str,
    cross_text: str | None = None,
) -> dict[str, object]:
    guard = data.get("guard_until")
    guard_until = guard if isinstance(guard, str) else None
    result: dict[str, object] = {
        "pattern": _passage_fingerprint(
            page_text, str(data["pattern"]), guard_until
        )
    }
    gat_pattern = data.get("gat_pattern")
    if gat_pattern is not None:
        result["gat_pattern"] = _passage_fingerprint(
            page_text, str(gat_pattern), guard_until
        )
    requires = data.get("requires") or ()
    if requires:
        result["requires"] = [
            _passage_fingerprint(page_text, str(pattern), guard_until)
            for pattern in requires  # type: ignore[union-attr]
        ]
    cross_check = data.get("cross_check")
    if cross_check is not None:
        cross_pattern = (
            cross_check.pattern
            if hasattr(cross_check, "pattern")
            else cross_check["pattern"]  # type: ignore[index]
        )
        if cross_text is None:
            if cross_pattern == CROSS_PATTERN:
                cross_text = (
                    "Confirmacion independiente Cuenta Digital Tasa anual 7.50%."
                )
            elif cross_pattern == NO_GAT_PATTERN:
                cross_text = _no_gat_text()
            else:
                raise AssertionError("cross context text is required")
        result["cross_check"] = _passage_fingerprint(
            cross_text, str(cross_pattern), guard_until
        )
    valid_until_pattern = data.get("valid_until_pattern")
    if valid_until_pattern is not None:
        result["valid_until"] = _passage_fingerprint(
            page_text, str(valid_until_pattern), guard_until
        )
    return result


def _product(**overrides: object) -> SavingsProduct:
    context_page = overrides.pop("context_page", None)
    cross_context_page = overrides.pop("cross_context_page", None)
    data: dict[str, object] = {
        "id": "cuenta_digital",
        "institution_id": "bank_uno",
        "name": "Cuenta Digital a la vista",
        "term_days": None,
        "conditions": "A la vista, sin plazo y sin comisiones.",
        "min_amount": None,
        "max_amount": None,
        "rate_kind": SavingsRateKind.FIJA,
        "compounding": SavingsCompounding.MONTHLY,
        "source_url": "https://bank.test/page",
        "format": SavingsSourceFormat.HTML,
        "pattern": PRIMARY_PATTERN,
        "valid_until_pattern": VALID_PATTERN,
    }
    data.update(overrides)
    pattern = data.get("pattern")
    if pattern is not None and "context_fingerprints" not in data:
        if context_page is None:
            if pattern == PRIMARY_PATTERN:
                context_page = _page_text()
            elif pattern == NO_GAT_PATTERN:
                context_page = _no_gat_text()
            else:
                raise AssertionError("context_page is required for a custom pattern")
        data["context_fingerprints"] = _context_fingerprints_for(
            data,
            context_page,  # type: ignore[arg-type]
            cross_context_page,  # type: ignore[arg-type]
        )
    return SavingsProduct.model_validate(data)


def _document(products: tuple[SavingsProduct, ...] | None = None) -> SavingsRatesDocument:
    return SavingsRatesDocument(
        schema_version=2,
        institutions=(_institution(),),
        products=products or (_product(),),
    )


def test_normalization_and_visible_text_helpers() -> None:
    from mx_bank_monitor.domain.savings_rates import normalize_text, visible_text_from_html

    raw = (
        "<html><style>.x{}</style><script>alert(1)</script><body>  A\u00a0 <b>B</b>  </body></html>"
    )
    assert normalize_text(" A\u00a0  B ") == "A B"
    assert visible_text_from_html(raw) == "A B"
    assert is_official_url("https://sub.bank.test/path", ("bank.test",)) is True
    assert is_official_url("http://bank.test/path", ("bank.test",)) is False
    assert is_official_url("https://bank.test.evil/path", ("bank.test",)) is False
    assert parse_spanish_date("16 de noviembre 2026") == date(2026, 11, 16)
    assert parse_spanish_date("06/01/2027") == date(2027, 1, 6)
    assert parse_spanish_date("2027-01-15") == date(2027, 1, 15)


def test_happy_path_publishes_and_keeps_all_result_fields() -> None:
    product = _product()
    first = _page(_page_text(), sha="1" * 64)
    second = _page(_page_text(), sha="2" * 64)
    result = evaluate_product(_institution(), product, (first, second), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.PUBLISHED
    assert result.reason_codes == ()
    assert result.rate == Decimal("7.50")
    assert result.gat_nominal == Decimal("7.76")
    assert result.gat_real == Decimal("3.84")
    assert result.reading_date == READING_DATE
    assert result.expiry == date(2027, 1, 6)
    assert result.quote == extract_pattern(_page_text(), PRIMARY_PATTERN).values.quote
    assert result.sha256 == "1" * 64
    assert result.next_history.last_published is not None
    assert result.next_history.pending_change is None


def test_validity_missing_is_allowed_and_recorded() -> None:
    product = _product(valid_until_pattern=None)
    page = _page(_page_text())
    result = evaluate_product(_institution(), product, (page, page), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.PUBLISHED
    assert result.valid_until is None
    assert result.expiry == date(2027, 1, 6)


def test_official_domain_rule_fails_for_final_url_outside_domains() -> None:
    product = _product(valid_until_pattern=None)
    page = _page(_page_text(), final_url="https://evil.test/page")
    result = evaluate_product(_institution(), product, (page, page), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.OFFICIAL_DOMAIN.value in result.reason_codes


def test_quote_found_not_found_ambiguous_and_too_long() -> None:
    product = _product(valid_until_pattern=None)
    missing = _page("Texto sin la cuenta.")
    result = evaluate_product(_institution(), product, (missing, missing), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.QUOTE_FOUND.value in result.reason_codes
    assert SavingsReasonCode.CONTEXT_CHANGED.value in result.reason_codes

    ambiguous_text = _page_text(rate="7.50") + " " + _page_text(rate="8.00")
    ambiguous = _page(ambiguous_text)
    result = evaluate_product(
        _institution(), product, (ambiguous, ambiguous), None, None, READING_DATE
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.QUOTE_FOUND.value in result.reason_codes
    assert "distinct" in (result.detail or "")

    long_pattern = (
        r"Cuenta Digital.{0,650}Tasa anual "
        r"(?P<rate>[0-9]{1,3}(?:\.[0-9]{1,2})?)%"
    )
    long_page = _page("Cuenta Digital " + "x" * 610 + " Tasa anual 7.50%")
    long_product = _product(
        pattern=long_pattern,
        valid_until_pattern=None,
        context_page=long_page.text,
    )
    assert extract_pattern(long_page.text, long_pattern).status == "too_long"
    result = evaluate_product(
        _institution(), long_product, (long_page, long_page), None, None, READING_DATE
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.QUOTE_FOUND.value in result.reason_codes


def test_in_force_rule_expired_and_inclusive_today() -> None:
    product = _product()
    expired = _page(_page_text(valid_until="2026-12-26"))
    result = evaluate_product(_institution(), product, (expired, expired), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.IN_FORCE.value in result.reason_codes
    assert result.expiry == date(2026, 12, 26)

    today = _page(_page_text(valid_until="2026-12-27"))
    result = evaluate_product(_institution(), product, (today, today), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.PUBLISHED

    bad_pattern = _product(
        valid_until_pattern=r"Sin fecha (?P<valid_until>[0-9]{4})",
        context_page=_page_text() + " Sin fecha 2026",
    )
    ok, parsed, _ = extract_validity(_page_text(), bad_pattern.valid_until_pattern)
    assert ok is False and parsed is None
    result = evaluate_product(_institution(), bad_pattern, (today, today), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.IN_FORCE.value in result.reason_codes


def test_gat_formula_tolerance_inflation_and_plausibility() -> None:
    assert implied_gat_nominal(Decimal("13.00"), SavingsCompounding.DAILY, None) == pytest.approx(
        Decimal("13.88"), abs=Decimal("0.01")
    )
    assert implied_gat_nominal(Decimal("7.50"), SavingsCompounding.MONTHLY, None) == pytest.approx(
        Decimal("7.76"), abs=Decimal("0.01")
    )
    assert implied_gat_nominal(Decimal("6.83"), SavingsCompounding.AT_TERM, 30) == pytest.approx(
        Decimal("7.05"), abs=Decimal("0.01")
    )
    assert implied_inflation(Decimal("7.76"), Decimal("3.84")) == pytest.approx(
        Decimal("0.03775"), abs=Decimal("0.0001")
    )

    passed, detail = check_gat(
        Decimal("7.50"), Decimal("7.76"), Decimal("3.84"), SavingsCompounding.MONTHLY, None
    )
    assert passed is True and detail is None
    passed, _ = check_gat(
        Decimal("7.50"), Decimal("7.76"), Decimal("3.84"), SavingsCompounding.DAILY, None
    )
    assert passed is False
    passed, detail = check_gat(
        Decimal("7.50"), Decimal("9.99"), Decimal("3.84"), SavingsCompounding.MONTHLY, None
    )
    assert passed is False and detail is not None
    passed, _ = check_gat(
        Decimal("7.50"), Decimal("7.76"), Decimal("10.00"), SavingsCompounding.MONTHLY, None
    )
    assert passed is False
    passed, _ = check_gat(Decimal("7.50"), Decimal("7.76"), None, SavingsCompounding.MONTHLY, None)
    assert passed is False
    # a one-cent rate change must not fit inside rounding tolerance
    passed, _ = check_gat(
        Decimal("7.51"), Decimal("7.76"), Decimal("3.84"), SavingsCompounding.MONTHLY, None
    )
    assert passed is False

    assert check_plausible(Decimal("0")) is False
    assert check_plausible(Decimal("0.01")) is True
    assert check_plausible(Decimal("20")) is True
    assert check_plausible(Decimal("20.01")) is False

    high = _page(_page_text(rate="25.00", gat_nominal="25.00", gat_real="20.00"))
    result = evaluate_product(
        _institution(), _product(valid_until_pattern=None), (high, high), None, None, READING_DATE
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.PLAUSIBLE.value in result.reason_codes


def test_gat_failure_reasons_in_domain_evaluation() -> None:
    product = _product(valid_until_pattern=None)
    wrong_gat = _page(_page_text(gat_nominal="9.99"))
    result = evaluate_product(
        _institution(), product, (wrong_gat, wrong_gat), None, None, READING_DATE
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.GAT_MATCHES.value in result.reason_codes

    wrong_inflation = _page(_page_text(gat_real="10.00"))
    result = evaluate_product(
        _institution(), product, (wrong_inflation, wrong_inflation), None, None, READING_DATE
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.GAT_MATCHES.value in result.reason_codes


def test_confirmed_by_second_method_requires_distinct_cross_check() -> None:
    no_gat_product = _product(pattern=NO_GAT_PATTERN, valid_until_pattern=None)
    page = _page(_no_gat_text())
    result = evaluate_product(
        _institution(), no_gat_product, (page, page), None, None, READING_DATE
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.CONFIRMED_BY_SECOND_METHOD.value in result.reason_codes

    cross_check = SavingsCrossCheck(
        url="https://bank.test/other",
        format=SavingsSourceFormat.HTML,
        pattern=CROSS_PATTERN,
    )
    with_cross = _product(
        pattern=NO_GAT_PATTERN,
        valid_until_pattern=None,
        cross_check=cross_check,
    )
    cross_page = _page(
        "Confirmacion independiente Cuenta Digital Tasa anual 7.50%.",
        url="https://bank.test/other",
    )
    result = evaluate_product(
        _institution(),
        with_cross,
        (page, page),
        (cross_page, cross_page),
        None,
        READING_DATE,
    )
    assert result.status is SavingsRateStatus.PUBLISHED

    wrong_cross = _page(
        "Confirmacion independiente Cuenta Digital Tasa anual 7.60%.",
        url="https://bank.test/other",
    )
    result = evaluate_product(
        _institution(),
        with_cross,
        (page, page),
        (wrong_cross, wrong_cross),
        None,
        READING_DATE,
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.CONFIRMED_BY_SECOND_METHOD.value in result.reason_codes

    same_url = _product(
        pattern=NO_GAT_PATTERN,
        valid_until_pattern=None,
        cross_check=SavingsCrossCheck(
            url="https://bank.test/page",
            format=SavingsSourceFormat.HTML,
            pattern=NO_GAT_PATTERN,
        ),
    )
    result = evaluate_product(
        _institution(), same_url, (page, page), (page, page), None, READING_DATE
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.CONFIRMED_BY_SECOND_METHOD.value in result.reason_codes

    failed_cross = (
        PageFailure(SavingsReasonCode.BLOCKED.value),
        PageFailure(SavingsReasonCode.BLOCKED.value),
    )
    result = evaluate_product(
        _institution(), with_cross, (page, page), failed_cross, None, READING_DATE
    )
    assert SavingsReasonCode.CONFIRMED_BY_SECOND_METHOD.value in result.reason_codes


def test_two_readings_must_match_values() -> None:
    cross_check = SavingsCrossCheck(
        url="https://bank.test/other",
        format=SavingsSourceFormat.HTML,
        pattern=CROSS_PATTERN,
    )
    product = _product(pattern=NO_GAT_PATTERN, valid_until_pattern=None, cross_check=cross_check)
    first = _page(_no_gat_text("7.50"))
    second = _page(_no_gat_text("7.60"))
    cross = _page(
        "Confirmacion independiente Cuenta Digital Tasa anual 7.50%.",
        url="https://bank.test/other",
    )
    result = evaluate_product(
        _institution(), product, (first, second), (cross, cross), None, READING_DATE
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.TWO_READINGS.value in result.reason_codes
    assert result.next_history.last_published is None


def test_large_change_thresholds_hold_and_confirm_on_later_day() -> None:
    assert change_is_large(Decimal("5"), Decimal("5.99")) is False
    assert change_is_large(Decimal("5"), Decimal("6.01")) is True
    assert change_is_large(Decimal("10"), Decimal("12.01")) is True
    assert change_is_large(Decimal("10"), Decimal("11.50")) is True
    assert change_is_large(Decimal("1"), Decimal("1.15")) is False
    assert change_is_large(Decimal("1"), Decimal("1.21")) is True

    product = _product(valid_until_pattern=None)
    page_small = _page(_page_text(rate="7.50"))
    day1 = evaluate_product(
        _institution(), product, (page_small, page_small), None, None, date(2026, 1, 1)
    )
    assert day1.status is SavingsRateStatus.PUBLISHED
    history = day1.next_history

    changed = _page(_page_text(rate="9.00", gat_nominal="9.38", gat_real="5.33"))
    day2 = evaluate_product(
        _institution(), product, (changed, changed), None, history, date(2026, 1, 2)
    )
    assert day2.status is SavingsRateStatus.HELD
    assert SavingsReasonCode.LARGE_CHANGE.value in day2.reason_codes
    assert day2.next_history.last_published is not None
    assert day2.next_history.last_published.rate == Decimal("7.50")
    assert day2.next_history.pending_change is not None
    assert day2.next_history.pending_change.rate == Decimal("9.00")

    same_day = evaluate_product(
        _institution(), product, (changed, changed), None, day2.next_history, date(2026, 1, 2)
    )
    assert same_day.status is SavingsRateStatus.HELD

    day3 = evaluate_product(
        _institution(), product, (changed, changed), None, day2.next_history, date(2026, 1, 3)
    )
    assert day3.status is SavingsRateStatus.PUBLISHED
    assert day3.rate == Decimal("9.00")
    assert day3.next_history.pending_change is None
    assert day3.next_history.last_published.rate == Decimal("9.00")

    reverted = evaluate_product(
        _institution(), product, (page_small, page_small), None, day2.next_history, date(2026, 1, 3)
    )
    assert reverted.status is SavingsRateStatus.PUBLISHED
    assert reverted.rate == Decimal("7.50")
    assert reverted.next_history.pending_change is None

    small_change_page = _page(_page_text(rate="8.00", gat_nominal="8.30", gat_real="4.37"))
    small_day2 = evaluate_product(
        _institution(),
        product,
        (small_change_page, small_change_page),
        None,
        history,
        date(2026, 1, 2),
    )
    assert small_day2.status is SavingsRateStatus.PUBLISHED
    assert small_day2.rate == Decimal("8.00")


def test_freshness_unreachable_until_expiry_and_failed_rule_hides_immediately() -> None:
    product = _product(valid_until_pattern=None)
    page = _page(_page_text())
    day1 = evaluate_product(_institution(), product, (page, page), None, None, date(2026, 1, 1))
    assert day1.expiry == date(2026, 1, 11)
    history = day1.next_history
    unreachable = PageFailure(SavingsReasonCode.UNREACHABLE.value, "timeout")

    stale = evaluate_product(
        _institution(), product, (unreachable, unreachable), None, history, date(2026, 1, 11)
    )
    assert stale.status is SavingsRateStatus.PUBLISHED
    assert stale.rate == Decimal("7.50")
    assert stale.reading_date == date(2026, 1, 1)
    assert stale.expiry == date(2026, 1, 11)
    assert SavingsReasonCode.UNREACHABLE.value in stale.notes

    expired = evaluate_product(
        _institution(), product, (unreachable, unreachable), None, history, date(2026, 1, 12)
    )
    assert expired.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.FRESHNESS.value in expired.reason_codes
    assert SavingsReasonCode.UNREACHABLE.value in expired.reason_codes

    no_history = evaluate_product(
        _institution(), product, (unreachable, unreachable), None, None, date(2026, 1, 2)
    )
    assert no_history.status is SavingsRateStatus.HIDDEN
    assert no_history.reason_codes == (SavingsReasonCode.UNREACHABLE.value,)

    missing = _page("La pagina cambio y ya no tiene la tasa.")
    failed = evaluate_product(
        _institution(), product, (missing, missing), None, history, date(2026, 1, 2)
    )
    assert failed.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.QUOTE_FOUND.value in failed.reason_codes

    blocked = PageFailure(SavingsReasonCode.BLOCKED.value, "HTTP 403")
    blocked_reuse = evaluate_product(
        _institution(), product, (blocked, blocked), None, history, date(2026, 1, 2)
    )
    assert blocked_reuse.status is SavingsRateStatus.PUBLISHED
    assert blocked_reuse.rate == Decimal("7.50")
    assert SavingsReasonCode.BLOCKED.value in blocked_reuse.notes
    blocked_first = evaluate_product(
        _institution(), product, (blocked, blocked), None, None, date(2026, 1, 2)
    )
    assert blocked_first.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.BLOCKED.value in blocked_first.reason_codes


def test_link_only_and_unreadable_previous_state_never_publish() -> None:
    institution = _institution(link_only=True, link_only_reason="Site blocks robots.")
    product = _product(
        pattern=None,
        link_only=True,
        link_only_reason="Site blocks robots.",
    )
    result = evaluate_product(
        institution,
        product,
        (PageFailure("blocked"), PageFailure("blocked")),
        None,
        None,
        READING_DATE,
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert result.reason_codes == (SavingsReasonCode.LINK_ONLY.value,)
    assert result.detail == "Site blocks robots."

    unreadable_history = ProductHistory(
        last_published=PublishedValue(
            rate=Decimal("7.50"),
            gat_nominal=Decimal("7.76"),
            gat_real=Decimal("3.84"),
            quote="old",
            reading_date=date(2026, 1, 1),
            sha256="a" * 64,
            expiry=date(2026, 1, 20),
            valid_until=None,
        ),
        pending_change=None,
    )
    page = _page(_page_text(rate="9.00", gat_nominal="9.38", gat_real="5.33"))
    result = evaluate_product(
        _institution(),
        _product(valid_until_pattern=None),
        (page, page),
        None,
        unreadable_history,
        READING_DATE,
        previous_state_unreadable=True,
    )
    assert result.status is SavingsRateStatus.HELD
    assert result.reason_codes == (SavingsReasonCode.PREVIOUS_STATE_UNREADABLE.value,)
    assert result.next_history.last_published is None
    assert result.next_history.pending_change is not None
    assert result.next_history.pending_change.rate == Decimal("9.00")
    assert result.next_history.withdrawn is True


def test_state_round_trip_and_invalid_state_rejected() -> None:
    product = _product(valid_until_pattern=None)
    page = _page(_page_text())
    result = evaluate_product(_institution(), product, (page, page), None, None, READING_DATE)
    state = SavingsState(products={product.id: result.next_history})
    payload = state_to_dict(state)
    assert payload["schema_version"] == 3
    parsed = parse_previous_state(payload, READING_DATE)
    assert parsed == state
    assert parse_previous_state({"schema_version": 1, "products": {}}).products == {}
    with pytest.raises(ValueError):
        parse_previous_state({"schema_version": 1, "products": {"x": {"bad": 1}}})
    with pytest.raises(ValueError):
        parse_previous_state({"schema_version": 4, "products": {}})
    corrupt_decimal = {
        "schema_version": 1,
        "products": {
            "x": {
                "last_published": {
                    "rate": "abc",
                    "gat_nominal": None,
                    "gat_real": None,
                    "quote": "q",
                    "reading_date": "2026-01-01",
                    "sha256": "a" * 64,
                    "expiry": "2026-01-11",
                    "valid_until": None,
                },
                "pending_change": None,
            }
        },
    }
    with pytest.raises(ValueError):
        parse_previous_state(corrupt_decimal, READING_DATE)


def test_config_rejects_extra_fields_unbounded_patterns_and_bad_links(tmp_path: Path) -> None:
    base = {
        "schema_version": 2,
        "institutions": [
            {
                "id": "bank_uno",
                "name": "Banco Uno",
                "kind": "banco",
                "official_domains": ["bank.test"],
                "public_url": "https://bank.test/",
            }
        ],
        "products": [
            {
                "id": "cuenta_digital",
                "institution_id": "bank_uno",
                "name": "Cuenta Digital",
                "term_days": None,
                "conditions": "A la vista.",
                "min_amount": "1",
                "max_amount": None,
                "rate_kind": "fija",
                "compounding": "daily",
                "source_url": "https://bank.test/page",
                "format": "html",
                "pattern": r"Cuenta Digital Tasa (?P<rate>[0-9]{1,2})%",
                "requires": [r"Cuenta Digital", r"minimo 1"],
                "context_fingerprints": {
                    "pattern": "0" * 64,
                    "requires": ["0" * 64, "0" * 64],
                },
            }
        ],
    }

    def load(payload: dict[str, object]):
        path = tmp_path / "savings_rates.yml"
        path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
        return load_savings_rates_document(path)

    valid = load(base)
    assert len(valid.products) == 1

    extra = yaml.safe_load(yaml.safe_dump(base))
    extra["products"][0]["rate"] = "7.50"
    with pytest.raises(ConfigValidationError, match="Extra inputs are not permitted"):
        load(extra)

    unbounded = yaml.safe_load(yaml.safe_dump(base))
    unbounded["products"][0]["pattern"] = r"Cuenta Digital.*Tasa (?P<rate>[0-9]{1,2})%"
    with pytest.raises(ConfigValidationError, match="unbounded"):
        load(unbounded)

    missing_pattern = yaml.safe_load(yaml.safe_dump(base))
    missing_pattern["products"][0].pop("pattern")
    with pytest.raises(ConfigValidationError, match="requires pattern"):
        load(missing_pattern)

    missing_context = yaml.safe_load(yaml.safe_dump(base))
    missing_context["products"][0].pop("context_fingerprints")
    with pytest.raises(ConfigValidationError, match="context_fingerprints"):
        load(missing_context)

    missing_requires_context = yaml.safe_load(yaml.safe_dump(base))
    missing_requires_context["products"][0]["context_fingerprints"]["requires"] = ["0" * 64]
    with pytest.raises(ConfigValidationError, match="one entry per requires"):
        load(missing_requires_context)

    linked = yaml.safe_load(yaml.safe_dump(base))
    linked["products"][0].pop("pattern")
    linked["products"][0].pop("context_fingerprints")
    linked["products"][0]["link_only"] = True
    with pytest.raises(ConfigValidationError, match="link_only_reason"):
        load(linked)

    bad_url = yaml.safe_load(yaml.safe_dump(base))
    bad_url["products"][0]["source_url"] = "http://bank.test/page"
    with pytest.raises(ConfigValidationError, match="https"):
        load(bad_url)

    wrong_host = yaml.safe_load(yaml.safe_dump(base))
    wrong_host["products"][0]["source_url"] = "https://other.test/page"
    with pytest.raises(ConfigValidationError, match="outside official domains"):
        load(wrong_host)

    bad_amount = yaml.safe_load(yaml.safe_dump(base))
    bad_amount["products"][0]["min_amount"] = 1.5
    with pytest.raises(ConfigValidationError, match="exact decimal text"):
        load(bad_amount)

    duplicate = yaml.safe_load(yaml.safe_dump(base))
    duplicate["products"].append(dict(duplicate["products"][0]))
    with pytest.raises(ConfigValidationError, match="duplicate product id"):
        load(duplicate)


def test_repository_savings_rates_config_has_47_products_and_no_rate_fields() -> None:
    root = Path(__file__).resolve().parents[1]
    path = root / "config" / "savings_rates.yml"
    document = load_savings_rates_document(path)
    assert len(document.products) == 47
    assert len(document.institutions) == 15
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "rate" not in raw["products"][0]


def _table_product() -> SavingsProduct:
    pattern = (
        r"Plazo 28 días 90 días Cuenta Tabla "
        r"(?P<rate>[0-9]{1,2}(?:\.[0-9]{1,2})?)% [0-9]{1,2}(?:\.[0-9]{1,2})?% "
        r"GAT nominal (?P<gat_nominal>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"[0-9]{1,2}(?:\.[0-9]{1,2})?% "
        r"GAT real (?P<gat_real>[0-9]{1,2}(?:\.[0-9]{1,2})?)%"
    )
    return _product(
        id="cuenta_tabla",
        name="Cuenta Tabla 28 días",
        term_days=28,
        conditions="Plazo fijo 28 días.",
        pattern=pattern,
        valid_until_pattern=None,
        context_page=_table_text(),
    )


def _table_text() -> str:
    return (
        "Plazo 28 días 90 días Cuenta Tabla 7.50% 8.50% "
        "GAT nominal 7.76% 8.80% GAT real 3.84% 4.52%."
    )


class _StaticReader:
    def __init__(self, first: dict[str, str], second: dict[str, str] | None = None) -> None:
        self._first = first
        self._second = second if second is not None else first

    def fetch_pass(self, requests: object, pass_number: int) -> dict[str, object]:
        source = self._first if pass_number == 1 else self._second
        return {
            url: _page(source.get(url, ""), url=url, sha=f"{pass_number}{index:063d}")
            for index, url in enumerate(source)
        }


def _run_mutation(
    text: str,
    *,
    product: SavingsProduct | None = None,
    second_text: str | None = None,
    reading_date: date = READING_DATE,
) -> dict[str, object]:
    from mx_bank_monitor.ingestion.savings_rates import run_savings_rates

    product = product or _product()
    document = SavingsRatesDocument(
        schema_version=2,
        institutions=(_institution(),),
        products=(product,),
    )
    reader = _StaticReader(
        {product.source_url: text},
        {product.source_url: second_text if second_text is not None else text},
    )
    run = run_savings_rates(
        document,
        reader,  # type: ignore[arg-type]
        SavingsState(),
        False,
        reading_date,
    )
    return dict(run.payload)


@pytest.mark.parametrize(
    ("mutation_text", "wrong_rate"),
    [
        (_page_text(rate="7.60"), "7.60"),
        (_page_text(rate="750"), "750"),
        (
            "Cuenta Digital a la vista sin plazo retira cuando quieras Tasa anual "
            "hasta 15.00% GAT nominal 7.76% GAT real 3.84% Vigencia hasta 2027-01-15.",
            "15.00",
        ),
        (_page_text(valid_until="2026-12-01"), "7.50"),
    ],
)
def test_mutation_of_rate_or_date_never_publishes_wrong_value(
    mutation_text: str, wrong_rate: str
) -> None:
    payload = _run_mutation(mutation_text)
    assert payload["tasas"] == []
    assert all(entry["tasa_anual_pct"] != wrong_rate for entry in payload["tasas"])  # type: ignore[index]


def test_mutation_drop_condition_and_change_term_fail_quote_found() -> None:
    no_condition = _page_text().replace(
        "Cuenta Digital a la vista sin plazo retira cuando quieras ", ""
    )
    assert _run_mutation(no_condition)["tasas"] == []
    changed_term = _page_text().replace("sin plazo", "plazo de 60 dias")
    assert _run_mutation(changed_term)["tasas"] == []


def test_mutation_swap_columns_fails_table_header_order() -> None:
    swapped = _table_text().replace("Plazo 28 días 90 días", "Plazo 90 días 28 días")
    payload = _run_mutation(swapped, product=_table_product())
    assert payload["tasas"] == []


def test_mutation_swap_products_is_caught_by_compounding_gat_check() -> None:
    # 7.50% monthly GAT 7.76%; 9.00% at 360 days GAT 9.00%. Swapping the pairs
    # breaks the GAT identity because the compounding differs by row.
    block_a = (
        "Producto Alfa a la vista sin plazo sin comisiones Tasa anual 7.50% "
        "GAT nominal 7.76% GAT real 3.84%"
    )
    block_b = (
        "Producto Beta plazo 360 días solo con membresía Beta Tasa anual 9.00% "
        "GAT nominal 9.00% GAT real 5.00%"
    )
    product_a = _product(
        id="producto_a",
        name="Producto Alfa a la vista",
        term_days=None,
        conditions="A la vista sin plazo y sin comisiones.",
        compounding=SavingsCompounding.MONTHLY,
        pattern=(
            r"Producto Alfa a la vista sin plazo sin comisiones Tasa anual "
            r"(?P<rate>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
            r"GAT nominal (?P<gat_nominal>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
            r"GAT real (?P<gat_real>[0-9]{1,2}(?:\.[0-9]{1,2})?)%"
        ),
        valid_until_pattern=None,
        context_page=f"{block_a} {block_b}",
    )
    product_b = _product(
        id="producto_b",
        name="Producto Beta plazo fijo",
        term_days=360,
        conditions="Plazo fijo 360 días. Solo con membresía Beta.",
        compounding=SavingsCompounding.AT_TERM,
        pattern=(
            r"Producto Beta plazo 360 días solo con membresía Beta Tasa anual "
            r"(?P<rate>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
            r"GAT nominal (?P<gat_nominal>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
            r"GAT real (?P<gat_real>[0-9]{1,2}(?:\.[0-9]{1,2})?)%"
        ),
        valid_until_pattern=None,
        context_page=f"{block_a} {block_b}",
    )
    swapped_rates = (
        "Producto Alfa a la vista sin plazo sin comisiones Tasa anual 9.00% "
        "GAT nominal 9.00% GAT real 5.00% "
        "Producto Beta plazo 360 días solo con membresía Beta Tasa anual 7.50% "
        "GAT nominal 7.76% GAT real 3.84%"
    )
    from mx_bank_monitor.ingestion.savings_rates import run_savings_rates

    document = SavingsRatesDocument(
        schema_version=2,
        institutions=(_institution(),),
        products=(product_a, product_b),
    )
    reader = _StaticReader({"https://bank.test/page": swapped_rates})
    run = run_savings_rates(document, reader, SavingsState(), False, READING_DATE)  # type: ignore[arg-type]
    assert run.payload["tasas"] == []

    good_reader = _StaticReader({"https://bank.test/page": block_a + " " + block_b})
    good = run_savings_rates(document, good_reader, SavingsState(), False, READING_DATE)  # type: ignore[arg-type]
    assert len(good.payload["tasas"]) == 2


def test_mutation_gat_of_another_row_and_second_reading_different() -> None:
    other_gat = _page_text(rate="7.50", gat_nominal="9.42", gat_real="5.33")
    payload = _run_mutation(other_gat)
    assert payload["tasas"] == []
    assert "gat_matches" in payload["solo_enlace"][0]["motivo"]  # type: ignore[index]

    second = _page_text(rate="8.00", gat_nominal="8.30", gat_real="4.37")
    payload = _run_mutation(_page_text(), second_text=second)
    assert payload["tasas"] == []
    assert "two_readings" in payload["solo_enlace"][0]["motivo"]  # type: ignore[index]


def test_mutation_table_gat_of_another_column_does_not_publish() -> None:
    # GAT values from the 90-day column paired with the 28-day rate fail GAT.
    bad = (
        "Plazo 28 días 90 días Cuenta Tabla 7.50% 8.50% "
        "GAT nominal 8.80% 7.76% GAT real 4.52% 3.84%."
    )
    payload = _run_mutation(bad, product=_table_product())
    assert payload["tasas"] == []


def test_implied_gat_values_for_mutation_helpers_are_decimal() -> None:
    value = implied_gat_nominal(Decimal("9.00"), SavingsCompounding.DAILY, None).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    assert isinstance(value, Decimal)
    assert Decimal("9.00") < value < Decimal("10.00")


def _split_evidence_product(**overrides: object) -> SavingsProduct:
    data: dict[str, object] = {
        "id": "producto_demo",
        "institution_id": "bank_uno",
        "name": "Producto Demo a la vista",
        "term_days": None,
        "conditions": "A la vista; retira cuando quieras.",
        "min_amount": None,
        "max_amount": None,
        "rate_kind": SavingsRateKind.FIJA,
        "compounding": SavingsCompounding.DAILY,
        "source_url": "https://bank.test/page",
        "format": SavingsSourceFormat.HTML,
        "pattern": (
            r"Producto Demo a la vista Tasa anual "
            r"(?P<rate>[0-9]{1,2}(?:\.[0-9]{1,2})?)%\."
        ),
        "gat_pattern": (
            r"Producto Demo a la vista GAT Nominal "
            r"(?P<gat_nominal>-?[0-9]{1,2}(?:\.[0-9]{1,2})?)% GAT Real "
            r"(?P<gat_real>-?[0-9]{1,2}(?:\.[0-9]{1,2})?)%\."
        ),
        "requires": (r"Producto Demo a la vista", r"retira cuando quieras"),
    }
    data.update(overrides)
    if data.get("pattern") is not None and "context_fingerprints" not in data:
        data["context_fingerprints"] = _context_fingerprints_for(
            data, _split_page_text()
        )
    return SavingsProduct.model_validate(data)


def _split_page_text(
    rate: str = "13.00", gat_nominal: str = "13.88", gat_real: str = "9.56"
) -> str:
    return (
        f"Producto Demo a la vista Tasa anual {rate}%. "
        + "x" * 650
        + f" Producto Demo a la vista GAT Nominal {gat_nominal}% "
        f"GAT Real {gat_real}%. A la vista; retira cuando quieras."
    )


def test_gat_pattern_separate_passage_requires_and_quotes_in_state() -> None:
    product = _split_evidence_product()
    page = _page(_split_page_text())
    result = evaluate_product(_institution(), product, (page, page), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.PUBLISHED
    assert result.rate == Decimal("13.00")
    assert result.gat_nominal == Decimal("13.88")
    assert result.gat_real == Decimal("9.56")
    assert len(result.quotes) >= 4
    joined = " ".join(result.quotes)
    assert "GAT Nominal 13.88%" in joined
    assert "retira cuando quieras" in joined
    state_payload = state_to_dict(SavingsState(products={product.id: result.next_history}))
    last = state_payload["products"][product.id]["last_published"]  # type: ignore[index]
    assert last["quotes"] == list(result.quotes)  # type: ignore[index]

    missing = _page(_split_page_text().replace("retira cuando quieras", "otra cosa"))
    hidden = evaluate_product(_institution(), product, (missing, missing), None, None, READING_DATE)
    assert hidden.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.QUOTE_FOUND.value in hidden.reason_codes

    ambiguous_rate = _page(_split_page_text() + " Producto Demo a la vista Tasa anual 14.00%.")
    hidden = evaluate_product(
        _institution(), product, (ambiguous_rate, ambiguous_rate), None, None, READING_DATE
    )
    assert hidden.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.QUOTE_FOUND.value in hidden.reason_codes

    ambiguous_gat = _page(
        _split_page_text() + " Producto Demo a la vista GAT Nominal 14.10% GAT Real 9.80%."
    )
    hidden = evaluate_product(
        _institution(), product, (ambiguous_gat, ambiguous_gat), None, None, READING_DATE
    )
    assert hidden.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.QUOTE_FOUND.value in hidden.reason_codes


def test_mutation_split_evidence_rate_digit_gat_row_and_second_reading_hidden() -> None:
    product = _split_evidence_product()
    good = _split_page_text()
    bad_rate = _page(_split_page_text(rate="13.01"))
    hidden = evaluate_product(
        _institution(), product, (bad_rate, bad_rate), None, None, READING_DATE
    )
    assert hidden.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.GAT_MATCHES.value in hidden.reason_codes

    bad_gat = _page(_split_page_text(gat_nominal="14.11", gat_real="10.00"))
    hidden = evaluate_product(_institution(), product, (bad_gat, bad_gat), None, None, READING_DATE)
    assert hidden.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.GAT_MATCHES.value in hidden.reason_codes

    second = _page(_split_page_text(rate="13.05"))
    hidden = evaluate_product(
        _institution(), product, (_page(good), second), None, None, READING_DATE
    )
    assert hidden.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.TWO_READINGS.value in hidden.reason_codes


def _asset_institution() -> SavingsInstitution:
    return SavingsInstitution(
        id="bank_uno",
        name="Banco Uno",
        kind=SavingsInstitutionKind.BANCO,
        official_domains=("bank.test",),
        official_asset_domains=("assets.bank-cdn.test",),
        public_url="https://bank.test/",
    )


def test_discover_link_accepts_declared_asset_document_and_rejects_html_or_unknown() -> None:
    product = _product(
        source_url="https://bank.test/producto",
        discover_link=SavingsDiscoverLink(pattern=r"/files/folleto\.pdf$"),
    )
    discovered_url = "https://assets.bank-cdn.test/files/folleto.pdf"
    doc = _page(_page_text(), url=discovered_url)
    landing = _page(
        "Producto",
        url="https://bank.test/producto",
        links=(discovered_url,),
    )
    published = evaluate_product(
        _asset_institution(),
        product,
        (doc, doc),
        None,
        None,
        READING_DATE,
        discovery_pages=(landing, landing),
    )
    assert published.status is SavingsRateStatus.PUBLISHED

    undeclared = _page(
        "Producto",
        url="https://bank.test/producto",
        links=("https://cdn.undeclared.test/files/folleto.pdf",),
    )
    hidden_unknown = evaluate_product(
        _asset_institution(),
        product,
        (doc, doc),
        None,
        None,
        READING_DATE,
        discovery_pages=(undeclared, undeclared),
    )
    assert hidden_unknown.status is SavingsRateStatus.HIDDEN
    assert hidden_unknown.reason_codes == (SavingsReasonCode.QUOTE_FOUND.value,)

    html_product = _product(
        source_url="https://bank.test/producto",
        discover_link=SavingsDiscoverLink(pattern=r"/files/folleto$"),
    )
    html_url = "https://assets.bank-cdn.test/files/folleto"
    html_doc = _page(_page_text(), url=html_url)
    html_landing = _page(
        "Producto",
        url="https://bank.test/producto",
        links=(html_url,),
    )
    hidden_html = evaluate_product(
        _asset_institution(),
        html_product,
        (html_doc, html_doc),
        None,
        None,
        READING_DATE,
        discovery_pages=(html_landing, html_landing),
    )
    assert hidden_html.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.QUOTE_FOUND.value in hidden_html.reason_codes or (
        SavingsReasonCode.OFFICIAL_DOMAIN.value in hidden_html.reason_codes
    )

    resolved_html = resolve_discover_link(
        html_landing,
        r"/files/folleto$",
        ("bank.test",),
        asset_domains=("assets.bank-cdn.test",),
    )
    assert resolved_html.status != "ok"


def test_promotional_cross_check_hides_when_purchase_condition_is_missing() -> None:
    leaflet = (
        "TASAS PROMOCIONALES Tasa anual 7.50% GAT nominal 7.76% GAT real 3.84% "
        "primeros $30,000 con vigencia."
    )
    pattern = (
        r"TASAS PROMOCIONALES Tasa anual (?P<rate>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"GAT nominal (?P<gat_nominal>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"GAT real (?P<gat_real>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"primeros \$30,000 con vigencia\."
    )
    cross_pattern = (
        r"Saldo con compra Primeros \$30,000 (?P<rate>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"Aplica con una compra al mes\."
    )
    table = "Saldo con compra Primeros $30,000 7.50% Aplica con una compra al mes."
    table_without_condition = "Saldo con compra Primeros $30,000 7.50%."
    product = _product(
        source_url="https://bank.test/producto",
        pattern=pattern,
        valid_until_pattern=None,
        context_page=leaflet,
        cross_context_page=table,
        discover_link=SavingsDiscoverLink(pattern=r"/files/folleto\.pdf$"),
        cross_check=SavingsCrossCheck(
            url="https://bank.test/producto",
            format=SavingsSourceFormat.HTML,
            pattern=cross_pattern,
        ),
        conditions="Una compra al mes; primeros $30,000.",
        min_amount=None,
        max_amount="30000",
        rate_kind=SavingsRateKind.PROMOCIONAL,
        compounding=SavingsCompounding.MONTHLY,
    )
    discovered = "https://assets.bank-cdn.test/files/folleto.pdf"
    doc = _page(leaflet, url=discovered)
    landing = _page(table, url="https://bank.test/producto", links=(discovered,))
    published = evaluate_product(
        _asset_institution(),
        product,
        (doc, doc),
        (landing, landing),
        None,
        READING_DATE,
        discovery_pages=(landing, landing),
    )
    assert published.status is SavingsRateStatus.PUBLISHED

    landing_missing = _page(
        table_without_condition,
        url="https://bank.test/producto",
        links=(discovered,),
    )
    hidden = evaluate_product(
        _asset_institution(),
        product,
        (doc, doc),
        (landing_missing, landing_missing),
        None,
        READING_DATE,
        discovery_pages=(landing_missing, landing_missing),
    )
    assert hidden.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.CONTEXT_CHANGED.value in hidden.reason_codes


def test_asset_domain_document_final_url_outside_declared_hosts_is_rejected() -> None:
    product = _product(
        source_url="https://bank.test/producto",
        discover_link=SavingsDiscoverLink(pattern=r"/files/folleto\.pdf$"),
    )
    discovered_url = "https://assets.bank-cdn.test/files/folleto.pdf"
    landing = _page(
        "Producto",
        url="https://bank.test/producto",
        links=(discovered_url,),
    )
    redirected = _page(
        _page_text(),
        url=discovered_url,
        final_url="https://evil.test/files/folleto.pdf",
    )
    result = evaluate_product(
        _asset_institution(),
        product,
        (redirected, redirected),
        None,
        None,
        READING_DATE,
        discovery_pages=(landing, landing),
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.OFFICIAL_DOMAIN.value in result.reason_codes


def test_config_rejects_asset_domain_as_source_url_or_public_url(tmp_path: Path) -> None:
    payload: dict[str, object] = {
        "schema_version": 2,
        "institutions": [
            {
                "id": "bank_uno",
                "name": "Banco Uno",
                "kind": "banco",
                "official_domains": ["bank.test"],
                "official_asset_domains": ["assets.bank-cdn.test"],
                "public_url": "https://bank.test/",
            }
        ],
        "products": [
            {
                "id": "cuenta_digital",
                "institution_id": "bank_uno",
                "name": "Cuenta Digital",
                "term_days": None,
                "conditions": "A la vista.",
                "min_amount": None,
                "max_amount": None,
                "rate_kind": "fija",
                "compounding": "daily",
                "source_url": "https://bank.test/page",
                "format": "html",
                "pattern": r"Cuenta Digital Tasa (?P<rate>[0-9]{1,2})%",
                "context_fingerprints": {"pattern": "0" * 64},
            }
        ],
    }

    def load(data: dict[str, object]):
        path = tmp_path / "savings_rates.yml"
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        return load_savings_rates_document(path)

    loaded = load(payload)
    assert loaded.institutions[0].official_asset_domains == ("assets.bank-cdn.test",)

    source_on_asset = yaml.safe_load(yaml.safe_dump(payload))
    source_on_asset["products"][0]["source_url"] = "https://assets.bank-cdn.test/page"
    with pytest.raises(ConfigValidationError, match="outside official domains"):
        load(source_on_asset)

    public_on_asset = yaml.safe_load(yaml.safe_dump(payload))
    public_on_asset["institutions"][0]["public_url"] = "https://assets.bank-cdn.test/"
    with pytest.raises(ConfigValidationError, match="public_url"):
        load(public_on_asset)

    cross_on_asset = yaml.safe_load(yaml.safe_dump(payload))
    cross_on_asset["products"][0]["cross_check"] = {
        "url": "https://assets.bank-cdn.test/tabla",
        "format": "html",
        "pattern": r"Tabla (?P<rate>[0-9]{1,2})%",
    }
    cross_on_asset["products"][0]["context_fingerprints"]["cross_check"] = "0" * 64
    with pytest.raises(ConfigValidationError, match="outside official domains"):
        load(cross_on_asset)


def test_discover_link_requires_exactly_one_official_link() -> None:
    product = _product(
        source_url="https://bank.test/producto",
        discover_link=SavingsDiscoverLink(pattern=r"/files/(?:folleto|folleto-2)\.pdf$"),
    )
    discovered_url = "https://bank.test/files/folleto.pdf"
    doc = _page(_page_text(), url=discovered_url)
    landing = _page(
        "Producto",
        url="https://bank.test/producto",
        links=("/files/folleto.pdf",),
    )
    result = evaluate_product(
        _institution(),
        product,
        (doc, doc),
        None,
        None,
        READING_DATE,
        discovery_pages=(landing, landing),
    )
    assert result.status is SavingsRateStatus.PUBLISHED

    duplicate = _page(
        "Producto",
        url="https://bank.test/producto",
        links=("/files/folleto.pdf", "https://bank.test/files/folleto.pdf"),
    )
    result = evaluate_product(
        _institution(),
        product,
        (doc, doc),
        None,
        None,
        READING_DATE,
        discovery_pages=(duplicate, duplicate),
    )
    assert result.status is SavingsRateStatus.PUBLISHED

    zero = _page("Producto", url="https://bank.test/producto", links=("/files/otro.pdf",))
    result = evaluate_product(
        _institution(),
        product,
        (doc, doc),
        None,
        None,
        READING_DATE,
        discovery_pages=(zero, zero),
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert result.reason_codes == (SavingsReasonCode.QUOTE_FOUND.value,)

    two = _page(
        "Producto",
        url="https://bank.test/producto",
        links=("/files/folleto.pdf", "/files/folleto-2.pdf"),
    )
    result = evaluate_product(
        _institution(),
        product,
        (doc, doc),
        None,
        None,
        READING_DATE,
        discovery_pages=(two, two),
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert result.reason_codes == (SavingsReasonCode.QUOTE_FOUND.value,)

    outside = _page(
        "Producto",
        url="https://bank.test/producto",
        links=("https://evil.test/files/folleto.pdf",),
    )
    result = evaluate_product(
        _institution(),
        product,
        (doc, doc),
        None,
        None,
        READING_DATE,
        discovery_pages=(outside, outside),
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert result.reason_codes == (SavingsReasonCode.QUOTE_FOUND.value,)


def test_config_check_conditions_and_literals(tmp_path: Path) -> None:
    def base_payload() -> dict[str, object]:
        return {
            "schema_version": 2,
            "institutions": [
                {
                    "id": "bank_uno",
                    "name": "Banco Uno",
                    "kind": "banco",
                    "official_domains": ["bank.test"],
                    "public_url": "https://bank.test/",
                }
            ],
            "products": [
                {
                    "id": "producto_demo",
                    "institution_id": "bank_uno",
                    "name": "Producto Demo",
                    "term_days": 360,
                    "conditions": "Monto mínimo $1; tope $10,000; plazo a un año.",
                    "min_amount": "1",
                    "max_amount": "10000",
                    "rate_kind": "fija",
                    "compounding": "at_term",
                    "source_url": "https://bank.test/page",
                    "format": "html",
                    "pattern": (
                        r"Producto Demo monto mínimo \$1 tope \$10,000 a un año "
                        r"Tasa anual (?P<rate>[0-9]{1,2})%"
                    ),
                    "context_fingerprints": {"pattern": "0" * 64},
                }
            ],
        }

    def load(payload: dict[str, object]):
        path = tmp_path / "savings_rates.yml"
        path.write_text(
            yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        return load_savings_rates_document(path)

    assert len(load(base_payload()).products) == 1

    dated = base_payload()
    dated["products"][0]["conditions"] = "Monto mínimo $1; vigencia al 30/12/2026."  # type: ignore[index]
    with pytest.raises(ConfigValidationError, match="lasting conditions"):
        load(dated)

    calculated = base_payload()
    calculated["products"][0]["conditions"] = "Monto mínimo $1; GAT calculado al 05/11/2026."  # type: ignore[index]
    with pytest.raises(ConfigValidationError, match="lasting conditions"):
        load(calculated)

    condition_number = base_payload()
    condition_number["products"][0]["conditions"] = "Monto mínimo $1; tope $200."  # type: ignore[index]
    with pytest.raises(ConfigValidationError, match="condition number 200"):
        load(condition_number)

    min_missing = base_payload()
    min_missing["products"][0]["min_amount"] = "50"  # type: ignore[index]
    with pytest.raises(ConfigValidationError, match="min_amount 50"):
        load(min_missing)

    max_missing = base_payload()
    max_missing["products"][0]["max_amount"] = "20000"  # type: ignore[index]
    with pytest.raises(ConfigValidationError, match="max_amount 20000"):
        load(max_missing)

    term_missing = base_payload()
    term_missing["products"][0]["term_days"] = 90  # type: ignore[index]
    with pytest.raises(ConfigValidationError, match="term_days 90"):
        load(term_missing)

    twelve_months = base_payload()
    twelve_months["products"][0]["term_days"] = 365  # type: ignore[index]
    twelve_months["products"][0]["pattern"] = (  # type: ignore[index]
        r"Producto Demo monto mínimo \$1 tope \$10,000 a 12 meses "
        r"Tasa anual (?P<rate>[0-9]{1,2})%"
    )
    assert load(twelve_months).products[0].term_days == 365

    linked = base_payload()
    linked_product = linked["products"][0]  # type: ignore[index]
    linked_product.pop("pattern")
    linked_product.pop("context_fingerprints")
    linked_product["link_only"] = True
    linked_product["link_only_reason"] = "Only a link is available."
    assert load(linked).products[0].link_only is True


def test_mutation_requires_amount_term_and_condition_numbers_hidden() -> None:
    text = (
        "Producto Números monto mínimo de $100 a un plazo de 30 días. "
        "Tasa anual 7.50% GAT nominal 7.76% GAT real 3.84%. Tope de $1,000."
    )
    product = _product(
        id="producto_numeros",
        name="Producto Números",
        term_days=30,
        conditions="Monto mínimo $100; plazo 30 días; tope $1,000.",
        min_amount=Decimal("100"),
        max_amount=Decimal("1000"),
        compounding=SavingsCompounding.MONTHLY,
        pattern=(
            r"Producto Números monto mínimo de \$100 a un plazo de 30 días\. "
            r"Tasa anual (?P<rate>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
            r"GAT nominal (?P<gat_nominal>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
            r"GAT real (?P<gat_real>[0-9]{1,2}(?:\.[0-9]{1,2})?)%\."
        ),
        requires=(r"Producto Números", r"Tope de \$1,000\."),
        valid_until_pattern=None,
        context_page=text,
    )
    good = _run_mutation(text, product=product)
    assert len(good["tasas"]) == 1

    for bad_text in (
        text.replace("$100", "$200"),
        text.replace("$1,000", "$2,000"),
        text.replace("30 días", "31 días"),
        text.replace("Tope de $1,000.", ""),
    ):
        assert _run_mutation(bad_text, product=product)["tasas"] == []


def test_no_gat_both_rate_and_cross_check_changed_together_is_honest_limit() -> None:
    cross_check = SavingsCrossCheck(
        url="https://bank.test/other",
        format=SavingsSourceFormat.HTML,
        pattern=CROSS_PATTERN,
    )
    product = _product(pattern=NO_GAT_PATTERN, valid_until_pattern=None, cross_check=cross_check)
    primary = _no_gat_text("7.50")
    cross = "Confirmacion independiente Cuenta Digital Tasa anual 7.50%."
    both_changed = _run_mutation(
        primary.replace("7.50", "7.70"),
        product=product,
    )
    # Changing only the primary hides it.
    assert both_changed["tasas"] == []
    document = SavingsRatesDocument(
        schema_version=2,
        institutions=(_institution(),),
        products=(product,),
    )
    changed_primary = primary.replace("7.50", "7.70")
    changed_cross = cross.replace("7.50", "7.70")
    reader = _StaticReader(
        {
            "https://bank.test/page": changed_primary,
            "https://bank.test/other": changed_cross,
        }
    )
    from mx_bank_monitor.ingestion.savings_rates import run_savings_rates

    run = run_savings_rates(document, reader, SavingsState(), False, READING_DATE)  # type: ignore[arg-type]
    assert len(run.payload["tasas"]) == 1
    assert run.payload["tasas"][0]["tasa_anual_pct"] == "7.70"


def test_withdrawn_rate_never_returns_on_unreachable_or_blocked() -> None:
    product = _product(valid_until_pattern=None)
    page = _page(_page_text())
    day1 = evaluate_product(_institution(), product, (page, page), None, None, date(2026, 1, 1))
    assert day1.status is SavingsRateStatus.PUBLISHED
    day2_page = _page("La pagina cambio y ya no tiene la tasa.")
    day2 = evaluate_product(
        _institution(), product, (day2_page, day2_page), None, day1.next_history, date(2026, 1, 2)
    )
    assert day2.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.QUOTE_FOUND.value in day2.reason_codes
    assert day2.next_history.withdrawn is True
    assert day2.next_history.last_published is not None
    unreachable = PageFailure(SavingsReasonCode.UNREACHABLE.value, "timeout")
    day3 = evaluate_product(
        _institution(),
        product,
        (unreachable, unreachable),
        None,
        day2.next_history,
        date(2026, 1, 3),
    )
    assert day3.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.UNREACHABLE.value in day3.reason_codes
    blocked = PageFailure(SavingsReasonCode.BLOCKED.value, "HTTP 403")
    day3_blocked = evaluate_product(
        _institution(),
        product,
        (blocked, blocked),
        None,
        day2.next_history,
        date(2026, 1, 3),
    )
    assert day3_blocked.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.BLOCKED.value in day3_blocked.reason_codes

    changed = _page(_page_text(rate="9.00", gat_nominal="9.38", gat_real="5.33"))
    held = evaluate_product(
        _institution(), product, (changed, changed), None, day1.next_history, date(2026, 1, 2)
    )
    assert held.status is SavingsRateStatus.HELD
    assert held.next_history.withdrawn is True
    assert held.next_history.last_published is not None
    held_then_down = evaluate_product(
        _institution(),
        product,
        (unreachable, unreachable),
        None,
        held.next_history,
        date(2026, 1, 3),
    )
    assert held_then_down.status is SavingsRateStatus.HIDDEN


WARNING_NOTICES = (
    "Esta promoción terminó.",
    "Promoción terminada.",
    "Promoción finalizada.",
    "La promoción ha terminado.",
    "La promoción ha finalizado.",
    "Promoción concluida.",
    "Oferta expirada.",
    "La oferta expiró.",
    "La promoción venció el 30 de noviembre de 2026.",
    "Tasa disponible hasta el 30 de noviembre de 2026.",
    "Promoción válida hasta el 30/11/2026.",
    "Promoción válida hasta el 30/11/26.",
    "Vigencia: 30/11/2026.",
    "Vigencia: del 01/11/2026 al 30/11/2026.",
    "Vigencia del 1 al 30 de noviembre de 2026.",
    "Válido hasta noviembre de 2026.",
    "Vigente hasta el 30 de noviembre.",
    "Vigente hasta el 30 de nov de 2026.",
    "Tasa aplicable hasta el 30 de noviembre de 2026.",
    "Contrataciones hasta el 30 de noviembre de 2026.",
    "A partir del 1 de febrero de 2027.",
    "A partir del 01/02/2027.",
    "Vigente a partir de febrero de 2027.",
    "Inicia el 1 de febrero de 2027.",
    "Vigente del 1 de febrero de 2027 al 1 de marzo de 2027.",
    "Producto no disponible.",
    "Ya no se ofrece este producto.",
    "Producto descontinuado.",
    "Tasa no vigente.",
    "Sólo clientes nuevos.",
    "Exclusivo para nuevos usuarios.",
    "Solo usuarios nuevos.",
    "Solo para tu primera inversión.",
    "Aplica en tu primera contratación.",
    "Durante el primer mes.",
    "Durante los primeros 90 días.",
    "Durante los primeros treinta días.",
    "Por 3 meses.",
    "Por tiempo limitado.",
    "Tasa promocional de bienvenida.",
    "Cancelada.",
    "Suspendimos esta tasa.",
    "Oferta agotada.",
    "Producto caducado.",
    "Producto retirado.",
    "Esta tasa está fuera de vigencia.",
    "Dejamos de ofrecer este producto.",
    "Exclusivo clientes de nuevo ingreso.",
    "Aplica por primera vez.",
    "Próximamente.",
    "Válido hasta fin de enero.",
    "Solo por hoy.",
    "Hasta agotar existencias.",
    "Durante los 3 primeros meses.",
    "Aplica del 01/02/2027 al 31/03/2027.",
    "Aplica del 01/12/2025 al 31/12/2025.",
)


@pytest.mark.parametrize("warning", WARNING_NOTICES)
def test_warning_text_beside_rate_hides(warning: str) -> None:
    product = _product(valid_until_pattern=None)
    text = _page_text() + " " + warning
    page = _page(text)
    result = evaluate_product(_institution(), product, (page, page), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.WARNING_TEXT.value in result.reason_codes


@pytest.mark.parametrize(
    "warning",
    [
        "Vigente hasta el 30 de noviembre de 2026.",
        "vigente al 30/11/2026.",
        "vigente al 30-11-2026.",
        "Ya no está disponible.",
        "Ya no aplica.",
        "Producto suspendido.",
        "Exclusivo nuevos clientes.",
        "Disponible desde el 1 de enero de 2027.",
        "Disponible a partir del 1 de enero de 2027.",
        "A partir del 1 de febrero.",
        "Promoción válida hasta el 30/11.",
        "Vigencia: del 01/11 al 30/11.",
        "Vigente del 1 de enero de 2027 al 1 de febrero de 2027.",
    ],
)
def test_additional_warning_wordings_and_dates_without_year_hide(warning: str) -> None:
    product = _product(valid_until_pattern=None)
    page = _page(_page_text() + " " + warning)
    result = evaluate_product(_institution(), product, (page, page), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.WARNING_TEXT.value in result.reason_codes


@pytest.mark.parametrize(
    "subject",
    [
        "Producto no disponible.",
        "Tasa no disponible.",
        "Oferta no disponible.",
        "Promoción no disponible.",
        "La promoción no está disponible.",
    ],
)
def test_no_disponible_hides_only_with_product_tasa_oferta_or_promocion(subject: str) -> None:
    product = _product(valid_until_pattern=None)
    page = _page(_page_text() + " " + subject)
    result = evaluate_product(_institution(), product, (page, page), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.WARNING_TEXT.value in result.reason_codes


def test_warning_text_ignores_ordinary_legal_text_and_current_range() -> None:
    ordinary = (
        " El retiro es al vencimiento y el plazo es por 30 días. "
        "Retiro Disponible No Disponible. Este beneficio no está disponible. "
        "Vigente del 1 de diciembre de 2026 al 27 de diciembre de 2026. "
        "Vigentes del 24 al 30 de diciembre de 2026. "
        "Aplica del 1 de diciembre de 2026 al 31 de diciembre de 2026."
    )
    page = _page(_page_text() + ordinary)
    product = _product(valid_until_pattern=None, context_page=page.text)
    result = evaluate_product(_institution(), product, (page, page), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.PUBLISHED


def test_warning_text_honors_expected_warnings_and_guard_until() -> None:
    allowed = _page(_page_text() + " Aplica por tiempo limitado.")
    product = _product(
        valid_until_pattern=None,
        conditions="A la vista; tasa por tiempo limitado.",
        expected_warnings=("por tiempo limitado",),
        context_page=allowed.text,
    )
    result = evaluate_product(_institution(), product, (allowed, allowed), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.PUBLISHED

    unexpected = _page(_page_text() + " Solo para clientes nuevos.")
    result = evaluate_product(
        _institution(), product, (unexpected, unexpected), None, None, READING_DATE
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.WARNING_TEXT.value in result.reason_codes

    bounded = _page(
        _page_text() + " Siguiente producto: esta promoción terminó y aplica para clientes nuevos."
    )
    guarded = _product(
        valid_until_pattern=None,
        guard_until="Siguiente producto:",
        context_page=bounded.text,
    )
    result = evaluate_product(_institution(), guarded, (bounded, bounded), None, None, READING_DATE)
    assert result.status is SavingsRateStatus.PUBLISHED
    unbounded = _product(valid_until_pattern=None)
    result = evaluate_product(
        _institution(), unbounded, (bounded, bounded), None, None, READING_DATE
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.WARNING_TEXT.value in result.reason_codes

    far = _page(_page_text() + " " + "x" * 400 + " Solo para clientes nuevos.")
    far_product = _product(valid_until_pattern=None, context_page=far.text)
    result = evaluate_product(
        _institution(), far_product, (far, far), None, None, READING_DATE
    )
    assert result.status is SavingsRateStatus.PUBLISHED


def test_guard_until_literal_excludes_previous_section_but_not_notice_before_rate() -> None:
    guard = "Fin de la promoción anterior."
    before_guard = _page(
        "Esta promoción terminó. " + guard + " " + _page_text()
    )
    product = _product(
        valid_until_pattern=None,
        guard_until=guard,
        context_page=before_guard.text,
    )
    result = evaluate_product(
        _institution(), product, (before_guard, before_guard), None, None, READING_DATE
    )
    assert result.status is SavingsRateStatus.PUBLISHED

    after_guard = _page(
        guard + " La promoción terminó. " + _page_text()
    )
    result = evaluate_product(
        _institution(), product, (after_guard, after_guard), None, None, READING_DATE
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.WARNING_TEXT.value in result.reason_codes


def test_config_expected_warnings_must_be_literally_in_conditions(tmp_path: Path) -> None:
    payload = {
        "schema_version": 2,
        "institutions": [
            {
                "id": "bank_uno",
                "name": "Banco Uno",
                "kind": "banco",
                "official_domains": ["bank.test"],
                "public_url": "https://bank.test/",
            }
        ],
        "products": [
            {
                "id": "producto_demo",
                "institution_id": "bank_uno",
                "name": "Producto Demo",
                "term_days": None,
                "conditions": "A la vista; tasa por tiempo limitado.",
                "min_amount": None,
                "max_amount": None,
                "rate_kind": "fija",
                "compounding": "daily",
                "source_url": "https://bank.test/page",
                "format": "html",
                "pattern": r"Producto Demo Tasa (?P<rate>[0-9]{1,2})%",
                "context_fingerprints": {"pattern": "0" * 64},
                "expected_warnings": ["por tiempo limitado"],
            }
        ],
    }
    path = tmp_path / "savings_rates.yml"
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    assert load_savings_rates_document(path).products[0].expected_warnings == (
        "por tiempo limitado",
    )
    payload["products"][0]["conditions"] = "A la vista."  # type: ignore[index]
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="expected_warnings"):
        load_savings_rates_document(path)


@pytest.mark.parametrize(
    ("field", "value", "conditions"),
    [
        ("guard_until", "Tasa Anual Fija: 8.5%", "A la vista."),
        ("guard_until", "Tasa 7.5 por ciento", "A la vista."),
        ("expected_warnings", ["tasa 7.5%"], "A la vista; tasa 7.5%."),
        ("expected_warnings", ["tasa 7.5 por ciento"], "A la vista; tasa 7.5 por ciento."),
    ],
)
def test_config_rejects_percentages_in_guard_until_and_expected_warnings(
    tmp_path: Path, field: str, value: object, conditions: str
) -> None:
    payload: dict[str, object] = {
        "schema_version": 2,
        "institutions": [
            {
                "id": "bank_uno",
                "name": "Banco Uno",
                "kind": "banco",
                "official_domains": ["bank.test"],
                "public_url": "https://bank.test/",
            }
        ],
        "products": [
            {
                "id": "producto_demo",
                "institution_id": "bank_uno",
                "name": "Producto Demo",
                "term_days": None,
                "conditions": conditions,
                "min_amount": None,
                "max_amount": None,
                "rate_kind": "fija",
                "compounding": "daily",
                "source_url": "https://bank.test/page",
                "format": "html",
                "pattern": (
                    r"Producto Demo tasa 7\.5 Tasa (?P<rate>[0-9]{1,2})%"
                ),
                "context_fingerprints": {"pattern": "0" * 64},
                field: value,
            }
        ],
    }
    path = tmp_path / "savings_rates.yml"
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="percentage"):
        load_savings_rates_document(path)


@pytest.mark.parametrize(
    "fragment",
    [
        "<div hidden>Oculto</div>",
        '<div aria-hidden="true">Oculto</div>',
        '<div style="display: none">Oculto</div>',
        '<div style="visibility:hidden">Oculto</div>',
        "<del>Oculto</del>",
        "<s>Oculto</s>",
        "<strike>Oculto</strike>",
        "<template>Oculto</template>",
        "<noscript>Oculto</noscript>",
    ],
)
def test_hidden_and_struck_html_is_not_visible(fragment: str) -> None:
    raw = f"<html><body><p>Antes</p>{fragment}<p>Despues</p></body></html>"
    assert visible_text_from_html(raw) == "Antes Despues"


def test_visible_html_handles_void_tags_and_hidden_rate_page_is_hidden() -> None:
    raw = '<img hidden src="x"><br hidden><p>Visible</p><input style="display:none"><span>Ok</span>'
    assert visible_text_from_html(raw) == "Visible Ok"

    hidden_page = (
        "<html><body><div hidden>" + _page_text() + "</div><p>Nueva tasa 9%</p></body></html>"
    )
    text = visible_text_from_html(hidden_page)
    page = _page(text)
    result = evaluate_product(
        _institution(),
        _product(valid_until_pattern=None),
        (page, page),
        None,
        None,
        READING_DATE,
    )
    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.QUOTE_FOUND.value in result.reason_codes


def test_plain_state_is_read_when_rate_and_dates_are_plausible() -> None:
    base = {
        "schema_version": 3,
        "products": {
            "cuenta_digital": {
                "last_published": {
                    "rate": "7.50",
                    "gat_nominal": "7.76",
                    "gat_real": "3.84",
                    "quote": "q",
                    "quotes": ["q"],
                    "reading_date": READING_DATE.isoformat(),
                    "sha256": "a" * 64,
                    "expiry": (READING_DATE + timedelta(days=10)).isoformat(),
                    "valid_until": None,
                },
                "pending_change": None,
                "withdrawn": False,
            }
        },
    }
    parsed = parse_previous_state(base, READING_DATE)
    assert parsed.products["cuenta_digital"].last_published is not None

    def mutate(path: tuple[str, str], value: object) -> dict[str, object]:
        import copy

        payload = copy.deepcopy(base)
        payload["products"]["cuenta_digital"][path[0]][path[1]] = value  # type: ignore[index]
        return payload

    for rate in ("0", "-1", "20.01"):
        with pytest.raises(ValueError):
            parse_previous_state(mutate(("last_published", "rate"), rate), READING_DATE)
    with pytest.raises(ValueError):
        parse_previous_state(
            mutate(
                ("last_published", "reading_date"),
                (READING_DATE + timedelta(days=1)).isoformat(),
            ),
            READING_DATE,
        )
    with pytest.raises(ValueError):
        parse_previous_state(
            mutate(
                ("last_published", "expiry"),
                (READING_DATE + timedelta(days=11)).isoformat(),
            ),
            READING_DATE,
        )


def test_unreadable_previous_state_holds_pending_until_a_later_day_confirms() -> None:
    product = _product(valid_until_pattern=None)
    page = _page(_page_text())
    first = evaluate_product(
        _institution(),
        product,
        (page, page),
        None,
        None,
        READING_DATE,
        previous_state_unreadable=True,
    )
    assert first.status is SavingsRateStatus.HELD
    assert first.reason_codes == (SavingsReasonCode.PREVIOUS_STATE_UNREADABLE.value,)
    assert first.next_history.last_published is None
    assert first.next_history.pending_change is not None
    assert first.next_history.pending_change.rate == Decimal("7.50")

    same_day = evaluate_product(
        _institution(), product, (page, page), None, first.next_history, READING_DATE
    )
    assert same_day.status is SavingsRateStatus.HELD

    later_day = evaluate_product(
        _institution(),
        product,
        (page, page),
        None,
        first.next_history,
        READING_DATE + timedelta(days=1),
    )
    assert later_day.status is SavingsRateStatus.PUBLISHED
    assert later_day.rate == Decimal("7.50")

    true_first_run = evaluate_product(
        _institution(), product, (page, page), None, None, READING_DATE
    )
    assert true_first_run.status is SavingsRateStatus.PUBLISHED


def test_unreadable_previous_state_and_site_down_saves_needs_confirmation() -> None:
    product = _product(valid_until_pattern=None)
    unreachable = (
        PageFailure(SavingsReasonCode.UNREACHABLE.value, "timeout"),
        PageFailure(SavingsReasonCode.UNREACHABLE.value, "timeout"),
    )
    down = evaluate_product(
        _institution(),
        product,
        unreachable,
        None,
        None,
        READING_DATE,
        previous_state_unreadable=True,
    )
    assert down.status is SavingsRateStatus.HIDDEN
    assert down.next_history.needs_confirmation is True
    assert down.next_history.pending_change is None

    payload = state_to_dict(SavingsState(products={product.id: down.next_history}))
    product_state = payload["products"][product.id]  # type: ignore[index]
    assert product_state["needs_confirmation"] is True
    parsed = parse_previous_state(payload, READING_DATE)
    assert parsed.products[product.id].needs_confirmation is True

    still_down = evaluate_product(
        _institution(),
        product,
        unreachable,
        None,
        parsed.products[product.id],
        READING_DATE + timedelta(days=1),
    )
    assert still_down.status is SavingsRateStatus.HIDDEN
    assert still_down.next_history.needs_confirmation is True

    page = _page(_page_text())
    first_read = evaluate_product(
        _institution(),
        product,
        (page, page),
        None,
        still_down.next_history,
        READING_DATE + timedelta(days=1),
    )
    assert first_read.status is SavingsRateStatus.HELD
    assert first_read.reason_codes == (SavingsReasonCode.PREVIOUS_STATE_UNREADABLE.value,)
    assert first_read.next_history.needs_confirmation is False
    assert first_read.next_history.pending_change is not None
    assert first_read.next_history.pending_change.rate == Decimal("7.50")

    same_day = evaluate_product(
        _institution(),
        product,
        (page, page),
        None,
        first_read.next_history,
        READING_DATE + timedelta(days=1),
    )
    assert same_day.status is SavingsRateStatus.HELD

    confirmed = evaluate_product(
        _institution(),
        product,
        (page, page),
        None,
        first_read.next_history,
        READING_DATE + timedelta(days=2),
    )
    assert confirmed.status is SavingsRateStatus.PUBLISHED
    assert confirmed.rate == Decimal("7.50")
    assert confirmed.next_history.needs_confirmation is False


def test_repo_config_has_literal_gaps_expected_warnings_and_requirements() -> None:
    root = Path(__file__).resolve().parents[1]
    document = load_savings_rates_document(root / "config" / "savings_rates.yml")
    products = {item.id: item for item in document.products}
    for product in document.products:
        if product.link_only:
            continue
        texts = [product.pattern or "", product.gat_pattern or "", *product.requires]
        if product.valid_until_pattern:
            texts.append(product.valid_until_pattern)
        if product.cross_check is not None:
            texts.append(product.cross_check.pattern)
        assert all(".{" not in text for text in texts), product.id

    finsus = products["finsus_inversion_plazo_fijo_360_dias"]
    assert finsus.link_only is True
    assert finsus.link_only_reason is not None
    assert "500,000" in finsus.link_only_reason
    assert "43,450" in finsus.link_only_reason
    assert "8.69%" in finsus.link_only_reason

    kapital = products["kapital_inversion_pagare_360_dias_desde_1_000"]
    assert kapital.max_amount == Decimal("49999.99")
    assert kapital.name == "Inversión Pagaré 360 días ($1,000-$49,999.99)"

    compartamos = products["compartamos_inversiones_compartamos_360_dias"]
    assert "cuenta Mis Ahorros Compartamos" in compartamos.conditions
    assert any("Mis Ahorros Compartamos" in item for item in compartamos.requires)

    for product in document.products:
        assert product.guard_until is None or "%" not in product.guard_until, product.id
        assert all("%" not in warning for warning in product.expected_warnings), product.id
    plata_ahorro = products["plata_ahorro_flexible_con_plata"]
    assert plata_ahorro.guard_until is not None
    assert "Ahorro Ultra" in plata_ahorro.guard_until
    assert "por ciento" not in plata_ahorro.guard_until.casefold()

    for pid in (
        "uala_cuenta_con_rendimiento_tasa_plus_mas_alta",
        "uala_cuenta_con_rendimiento_tasa_plus",
    ):
        product = products[pid]
        assert "portabilidad de nómina" in product.conditions
        assert "final del mes" in product.conditions
        assert "alcanzar la meta" in product.conditions
        assert any("portabilidad de tu nómina" in item for item in product.requires)
        assert any("último día del mes" in item for item in product.requires)

    reserva = products["uala_reserva_a_plazo_365_dias"]
    assert "no puede retirarse" in reserva.conditions
    assert "cancelarse antes del vencimiento" in reserva.conditions
    assert any("cancelarla ni retirar antes" in item for item in reserva.requires)

    didi_ids = ("didi_didi_cuenta_primeros_10_000", "didi_didi_cuenta_resto_del_saldo")
    bbva_ids = (
        "bbva_pagare_digital_28_dias_2_000_49_999_99",
        "bbva_pagare_digital_91_dias_2_000_49_999_99",
        "bbva_pagare_tradicional_360_dias_2_000_49_999_99",
    )
    openbank_ids = (
        "openbank_apartados_open_primeros_30_000_con_compra",
        "openbank_apartados_open_tasa_ordinaria_hasta_1_000_000",
        "openbank_apartados_open_saldo_mayor_a_1_000_000",
    )
    assert {item.id for item in document.products if item.discover_link is not None} == set(
        didi_ids + openbank_ids + bbva_ids
    )
    openbank = document.institution_by_id("openbank")
    assert openbank.official_asset_domains == ("assets.santandermedia.com",)
    promo = products["openbank_apartados_open_primeros_30_000_con_compra"]
    assert promo.cross_check is not None
    assert "Aplica con una compra, pago de servicios o recarga al mes" in (
        promo.cross_check.pattern
    )
    assert "compra" in promo.conditions
    for didi_id in didi_ids:
        didi = products[didi_id]
        assert didi.discover_link is not None
        # The leaflet states a rate that does not match its own GAT, so it is never the source.
        assert "costos-y-comisiones" in didi.discover_link.pattern
        assert "tope mensual de depósitos" in didi.conditions
    ahorro_hey = products["hey_ahorro_hey_a_la_vista"]
    assert ahorro_hey.gat_pattern is None
    assert "gat_nominal" not in (ahorro_hey.pattern or "")
    for hidden_id in (
        "stori_stori_apartados_a_la_vista",
        "stori_stori_inversion_30_dias",
        "stori_stori_inversion_90_dias",
        "stori_stori_inversion_360_dias",
    ):
        hidden_product = products[hidden_id]
        assert hidden_product.link_only is True
        assert hidden_product.pattern is None
        assert hidden_product.context_fingerprints is None
        assert hidden_product.link_only_reason is not None
    for product in document.products:
        if product.pattern is None:
            continue
        fingerprints = product.context_fingerprints
        assert fingerprints is not None
        assert len(fingerprints.pattern) == 64
        assert len(fingerprints.requires) == len(product.requires)
        if product.gat_pattern is not None:
            assert fingerprints.gat_pattern is not None
        if product.cross_check is not None:
            assert fingerprints.cross_check is not None
        if product.valid_until_pattern is not None:
            assert fingerprints.valid_until is not None


def test_two_leaflet_editions_are_ambiguous_and_hide() -> None:
    landing = _page(
        "Producto",
        url="https://www.storicard.com/stori-cuentamas",
        links=(
            "/files/stori-cuentamas/folleto-informativo-depositos.pdf?v=20260113",
            "/files/stori-cuentamas/folleto-informativo-depositos.pdf?v=20261220",
        ),
    )
    pattern = (
        r"^https://www\.storicard\.com/files/stori-cuentamas/"
        r"folleto-informativo-depositos\.pdf\?v=[0-9]{8}$"
    )
    resolved = resolve_discover_link(landing, pattern, ("storicard.com",))
    assert resolved.status == "ambiguous"
    product = _product(
        source_url="https://www.storicard.com/stori-cuentamas",
        discover_link=SavingsDiscoverLink(pattern=pattern),
    )
    document = SavingsRatesDocument(
        schema_version=2,
        institutions=(
            SavingsInstitution(
                id="bank_uno",
                name="Banco Uno",
                kind=SavingsInstitutionKind.SOFIPO,
                official_domains=("storicard.com",),
                public_url="https://www.storicard.com/",
            ),
        ),
        products=(product,),
    )
    doc_page = _page(_page_text(), url="https://www.storicard.com/files/folleto.pdf?v=20260113")
    reading = {
        "https://www.storicard.com/stori-cuentamas": (landing, landing),
        "https://www.storicard.com/files/folleto.pdf?v=20260113": (doc_page, doc_page),
    }

    class _Reader:
        def fetch_pass(self, requests: object, pass_number: int) -> dict[str, object]:
            return {
                url: pair[pass_number - 1]
                for url, pair in reading.items()
                if url in requests  # type: ignore[operator]
            }

    from mx_bank_monitor.ingestion.savings_rates import run_savings_rates

    run = run_savings_rates(document, _Reader(), SavingsState(), False, READING_DATE)  # type: ignore[arg-type]
    assert run.payload["tasas"] == []
    assert run.evaluations[product.id].reason_codes == (SavingsReasonCode.QUOTE_FOUND.value,)


def test_script_heavy_html_is_parsed_under_two_seconds() -> None:
    from mx_bank_monitor.domain.savings_rates import page_text_and_links_from_html

    raw = "<script " * (300 * 1024 // 8)
    started = time.monotonic()
    text, links = page_text_and_links_from_html(raw)
    elapsed = time.monotonic() - started
    assert elapsed < 2.0
    assert text == ""
    assert links == ()


def test_rates_contract_uses_exact_keys_types_and_never_writes_gat_real() -> None:
    from mx_bank_monitor.domain.savings_rates import ProductEvaluation
    from mx_bank_monitor.ingestion.savings_rates import build_rates_payload

    institution = _institution()
    product = _product(
        term_days=360,
        conditions="Monto mínimo $1; tope $10.50; plazo 360 días.",
        min_amount=Decimal("1"),
        max_amount=Decimal("10.50"),
        rate_kind=SavingsRateKind.PROMOCIONAL,
        pattern=(
            r"Cuenta Digital monto mínimo \$1 tope \$10\.50 plazo 360 días "
            r"Tasa anual (?P<rate>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
            r"GAT nominal (?P<gat_nominal>-?[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
            r"GAT real (?P<gat_real>-?[0-9]{1,2}(?:\.[0-9]{1,2})?)%"
        ),
        context_page=(
            "Cuenta Digital monto mínimo $1 tope $10.50 plazo 360 días "
            "Tasa anual 7.50% GAT nominal 7.76% GAT real 3.84% "
            "Vigencia hasta 2027-01-15"
        ),
    )
    evaluation = ProductEvaluation(
        product_id=product.id,
        institution_id=institution.id,
        status=SavingsRateStatus.PUBLISHED,
        reason_codes=(),
        reading_date=READING_DATE,
        quote="Cuenta Digital 7.50%",
        sha256="a" * 64,
        expiry=READING_DATE + timedelta(days=10),
        rate=Decimal("7.50"),
        gat_nominal=Decimal("7.76"),
        gat_real=Decimal("3.84"),
    )
    document = _document((product,))
    payload = build_rates_payload(document, {product.id: evaluation}, READING_DATE)
    assert set(payload) == {"generado", "tasas", "solo_enlace"}
    assert payload["generado"] == "2026-12-27"
    rate = payload["tasas"][0]  # type: ignore[index]
    assert set(rate) == {
        "id",
        "institucion",
        "tipo",
        "producto",
        "tasa_anual_pct",
        "tipo_tasa",
        "plazo_dias",
        "condiciones",
        "monto_minimo_mxn",
        "monto_maximo_mxn",
        "gat_nominal_pct",
        "url",
        "leida_el",
        "vence_el",
        "cita",
    }
    assert rate["id"] == product.id
    assert rate["institucion"] == institution.name
    assert rate["tipo"] == "banco"
    assert rate["producto"] == product.name
    assert rate["tasa_anual_pct"] == "7.50"
    assert rate["tipo_tasa"] == "promocional"
    assert rate["plazo_dias"] == 360
    assert isinstance(rate["plazo_dias"], int)
    assert rate["condiciones"] == product.conditions
    assert rate["monto_minimo_mxn"] == "1"
    assert rate["monto_maximo_mxn"] == "10.50"
    assert rate["gat_nominal_pct"] == "7.76"
    assert rate["url"] == product.source_url
    assert rate["leida_el"] == READING_DATE.isoformat()
    assert rate["vence_el"] == (READING_DATE + timedelta(days=10)).isoformat()
    assert rate["cita"] == "Cuenta Digital 7.50%"
    assert "gat_real" not in rate
    assert "gat_real_pct" not in rate

    hidden = ProductEvaluation(
        product_id=product.id,
        institution_id=institution.id,
        status=SavingsRateStatus.HIDDEN,
        reason_codes=(SavingsReasonCode.WARNING_TEXT.value,),
        reading_date=None,
        quote=None,
        sha256=None,
        expiry=None,
    )
    link_payload = build_rates_payload(document, {product.id: hidden}, READING_DATE)
    entry = link_payload["solo_enlace"][0]  # type: ignore[index]
    assert set(entry) == {"institucion", "producto", "url", "motivo"}
    assert entry["url"] == product.source_url
    assert entry["motivo"] == "warning_text"


ARBITRARY_CONTEXT_SENTENCES = (
    "El equipo publica información actualizada cada semana.",
    "Consulta los términos completos en la sección de ayuda.",
    "Los depósitos se reflejan en tu cuenta después de la confirmación.",
    "La aplicación móvil muestra el saldo disponible en todo momento.",
    "Para dudas, escribe al centro de atención por chat.",
    "El banco mantiene canales digitales abiertos todos los días hábiles.",
    "Revisa tu correo para recibir las notificaciones del servicio.",
    "La información de esta página corresponde al producto seleccionado.",
    "Puedes descargar el contrato en formato PDF desde el portal.",
    "Los datos personales se resguardan conforme a la normativa aplicable.",
    "El horario de atención telefónica aparece en la parte inferior.",
    "La plataforma permite consultar movimientos desde cualquier dispositivo.",
    "Este apartado explica cómo usar la herramienta de simulación.",
    "Los importes mostrados se expresan en pesos mexicanos.",
    "La institución publica avisos importantes en la sección de noticias.",
    "Para conocer más detalles, visita la página principal del sitio.",
    "El servicio al cliente responde las preguntas frecuentes en línea.",
    "La cuenta incluye una tarjeta digital para compras en comercios.",
    "Puedes actualizar tus datos de contacto desde la configuración.",
    "La navegación del portal utiliza un menú sencillo e intuitivo.",
    "El resumen mensual presenta los movimientos agrupados por categoría.",
    "La seguridad de la sesión se refuerza con un código de verificación.",
    "Las condiciones generales aparecen descritas en el documento adjunto.",
    "La interfaz permite cambiar el idioma y el formato de moneda.",
    "Envía tus comentarios mediante el formulario disponible en el sitio.",
)


@pytest.mark.parametrize("sentence", ARBITRARY_CONTEXT_SENTENCES)
def test_unseen_sentence_before_or_after_rate_hides_by_context_changed(
    sentence: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mx_bank_monitor.domain.savings_rates as savings_domain

    product = _product(valid_until_pattern=None)
    monkeypatch.setattr(savings_domain, "warning_text_for_page", lambda *_, **__: None)
    base = _page_text()
    for text in (f"{sentence} {base}", f"{base} {sentence}"):
        page = _page(text)
        result = evaluate_product(
            _institution(), product, (page, page), None, None, READING_DATE
        )
        assert result.status is SavingsRateStatus.HIDDEN
        assert SavingsReasonCode.CONTEXT_CHANGED.value in result.reason_codes
        assert SavingsReasonCode.WARNING_TEXT.value not in result.reason_codes


def test_context_fingerprint_normalizes_numbers_dates_and_months_but_not_words() -> None:
    pattern = r"Producto Ejemplo Tasa anual (?P<rate>[0-9]{1,3}(?:\.[0-9]{1,2})?)%"
    base = (
        "Aviso general del sitio. Producto Ejemplo Tasa anual 7.50% "
        "vigente del 15 de enero de 2027 al 28 de febrero de 2027. "
        "Consulta las condiciones generales."
    )
    base_fingerprint = context_fingerprint_for_passage(base, pattern)
    assert base_fingerprint is not None
    numbers_changed = (
        "Aviso general del sitio. Producto Ejemplo Tasa anual 12.75% "
        "vigente del 16 de enero de 2028 al 01 de enero de 2029. "
        "Consulta las condiciones generales."
    )
    assert context_fingerprint_for_passage(numbers_changed, pattern) == base_fingerprint
    longer_number = base.replace("7.50", "107.5")
    assert context_fingerprint_for_passage(longer_number, pattern) == base_fingerprint
    months_changed = base.replace("enero", "marzo").replace("febrero", "diciembre")
    assert context_fingerprint_for_passage(months_changed, pattern) == base_fingerprint
    abbreviated_base = (
        "Aviso general del sitio. Producto Ejemplo Tasa anual 7.50% "
        "vigente del 15 ene 2027 al 28 dic 2027. "
        "Consulta las condiciones generales."
    )
    abbreviated_months = (
        "Aviso general del sitio. Producto Ejemplo Tasa anual 7.50% "
        "vigente del 15 feb 2027 al 28 sep 2027. "
        "Consulta las condiciones generales."
    )
    assert context_fingerprint_for_passage(
        abbreviated_months, pattern
    ) == context_fingerprint_for_passage(abbreviated_base, pattern)
    word_changed = base.replace("condiciones generales", "condiciones especiales")
    assert context_fingerprint_for_passage(word_changed, pattern) != base_fingerprint


def test_skeleton_text_normalizes_number_separators_dates_and_adjacent_months() -> None:
    skeleton = skeleton_text(
        "Del 01/02/2027 al 31-12-2028: $1,234.50 el 15 de Septiembre de 2026; "
        "3 ene 2027; texto de mayo suelto."
    )
    assert "#/#/#" in skeleton
    assert "#-#-#" in skeleton
    assert "$#" in skeleton
    assert "# de M de #" in skeleton
    assert "# M #" in skeleton
    assert "texto de M suelto" in skeleton
    assert skeleton_text("mayo suelto") == "mayo suelto"
