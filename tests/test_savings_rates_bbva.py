"""BBVA pagaré products: "N mil" amounts and per-column evidence.

The fixtures are short and synthetic: only the table titles, column headers, and tier label
that the configured passages anchor to, with made-up values that differ in every column.
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest

from mx_bank_monitor.config import load_savings_rates_document
from mx_bank_monitor.config.savings_models import (
    SavingsCompounding,
    SavingsContextFingerprints,
    SavingsProduct,
    parse_spanish_date,
)
from mx_bank_monitor.domain.savings_rates import (
    FetchedPage,
    ProductEvaluation,
    SavingsRateStatus,
    SavingsReasonCode,
    context_fingerprint_for_passage,
    evaluate_product,
    implied_gat_nominal,
)

READING_DATE = date(2026, 12, 29)
LANDING_URL = "https://www.bbva.mx/personas/productos/inversion/inversion-a-plazo.html"
DOCUMENT_URL = "https://portal.bbva.mx/siabinternet/Repositorio/import/doctos/analisis/00018907.pdf"
DIGITAL_28 = "bbva_pagare_digital_28_dias_2_000_49_999_99"
DIGITAL_91 = "bbva_pagare_digital_91_dias_2_000_49_999_99"
TRADITIONAL_360 = "bbva_pagare_tradicional_360_dias_2_000_49_999_99"

DIGITAL_COLUMNS = (("3.00", 28), ("4.00", 91), ("5.00", 182))
TRADITIONAL_COLUMNS = (("6.00", 28), ("7.00", 90), ("8.00", 180), ("9.00", 360))
OWN_COLUMN = {
    DIGITAL_28: ("3.00", 28),
    DIGITAL_91: ("4.00", 91),
    TRADITIONAL_360: ("9.00", 360),
}

_DIGITAL_SUBHEADER = "Tas F a i j A a n 2 ual No G m A in T a l3 R G e A a T l4"
DIGITAL_HEADER = (
    "Pagaré Digital 28 Días 91 Días 182 Días Monto1 "
    f"{_DIGITAL_SUBHEADER} {_DIGITAL_SUBHEADER} "
    "Tas F a i j A a n 2 ual GAT Nominal3 R G e A a T l4"
)
TRADITIONAL_HEADER = (
    "Pagaré Tradicional 28 Días 90 Días 180 Días 360 Días "
    "Tasa GAT GAT Tasa Anual GAT GAT Tasa Anual GAT GAT Tasa Anual GAT GAT "
    "Monto1 Anual Fija2 Nominal3 Real4 Fija2 Nominal3 Real4 Fija2 Nominal3 Real4 "
    "Fija2 Nominal3 Real4"
)
FOOTNOTE = (
    "³GAT calculada antes de impuestos, fecha de cálculo 15 de Diciembre del 2026. "
    "Vigente hasta el 02 de Febrero del 2027. "
    "Las tasas son revisables diariamente y sujetas a cambios dependiendo de las "
    "variaciones de Mercado."
)


def _cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _gat(rate: str, days: int) -> tuple[Decimal, Decimal]:
    nominal = _cents(implied_gat_nominal(Decimal(rate), SavingsCompounding.AT_TERM, days))
    real = _cents(((1 + nominal / 100) / Decimal("1.04") - 1) * 100)
    return nominal, real


def _row(columns: tuple[tuple[str, int], ...]) -> str:
    cells = []
    for rate, days in columns:
        nominal, real = _gat(rate, days)
        cells.append(f"{rate}% {nominal}% {real}%")
    return f"De $2 mil a $49 mil {' '.join(cells)} De $50 mil a $99 mil"


DIGITAL_ROW = _row(DIGITAL_COLUMNS)
TRADITIONAL_ROW = _row(TRADITIONAL_COLUMNS)
GOOD_TEXT = f"{DIGITAL_HEADER} {DIGITAL_ROW} {TRADITIONAL_HEADER} {TRADITIONAL_ROW} {FOOTNOTE}"


def _repository_product(product_id: str) -> SavingsProduct:
    root = Path(__file__).resolve().parents[1]
    document = load_savings_rates_document(root / "config" / "savings_rates.yml")
    return next(item for item in document.products if item.id == product_id)


def _fingerprint(pattern: str) -> str:
    value = context_fingerprint_for_passage(GOOD_TEXT, pattern)
    assert value is not None
    return value


def _evaluate(
    product_id: str, text: str, *, reading_date: date = READING_DATE
) -> ProductEvaluation:
    """Evaluate a repository product, fingerprinted on the good synthetic text."""
    configured = _repository_product(product_id)
    assert configured.pattern is not None
    assert configured.valid_until_pattern is not None
    product = configured.model_copy(
        update={
            "context_fingerprints": SavingsContextFingerprints(
                pattern=_fingerprint(configured.pattern),
                requires=tuple(_fingerprint(item) for item in configured.requires),
                valid_until=_fingerprint(configured.valid_until_pattern),
            )
        }
    )
    root = Path(__file__).resolve().parents[1]
    institution = load_savings_rates_document(
        root / "config" / "savings_rates.yml"
    ).institution_by_id("bbva")
    landing = FetchedPage(
        requested_url=LANDING_URL,
        final_url=LANDING_URL,
        text="Inversión a plazo",
        sha256="a" * 64,
        links=(DOCUMENT_URL.replace("00018907", "00018905"), DOCUMENT_URL),
    )
    page = FetchedPage(
        requested_url=DOCUMENT_URL, final_url=DOCUMENT_URL, text=text, sha256="b" * 64
    )
    return evaluate_product(
        institution,
        product,
        (page, page),
        None,
        None,
        reading_date,
        discovery_pages=(landing, landing),
    )


@pytest.mark.parametrize("product_id", [DIGITAL_28, DIGITAL_91, TRADITIONAL_360])
def test_each_bbva_product_takes_its_own_column(product_id: str) -> None:
    result = _evaluate(product_id, GOOD_TEXT)
    rate, days = OWN_COLUMN[product_id]

    assert result.status is SavingsRateStatus.PUBLISHED, result.detail
    assert result.rate == Decimal(rate)
    assert (result.gat_nominal, result.gat_real) == _gat(rate, days)
    assert result.valid_until == date(2027, 2, 2)


def _swap(text: str, first: str, second: str) -> str:
    return text.replace(first, "\x00").replace(second, first).replace("\x00", second)


_EXTRA_CELL = "1.00% 1.00% -2.88%"
_DIGITAL_MUTATIONS = {
    "swapped_headers": GOOD_TEXT.replace(
        DIGITAL_HEADER, _swap(DIGITAL_HEADER, "28 Días", "91 Días")
    ),
    "missing_header": GOOD_TEXT.replace(" 182 Días", ""),
    "missing_cells": GOOD_TEXT.replace(
        DIGITAL_ROW, _row((DIGITAL_COLUMNS[0], DIGITAL_COLUMNS[2]))
    ),
    "extra_cells": GOOD_TEXT.replace(
        DIGITAL_ROW, DIGITAL_ROW.replace("De $50", f"{_EXTRA_CELL} De $50")
    ),
    "other_table_title": GOOD_TEXT.replace("Pagaré Digital", "Pagaré Negocios Pyme"),
    "other_tier": GOOD_TEXT.replace("De $2 mil a $49 mil", "De $5 mil a $49 mil"),
}
_TRADITIONAL_MUTATIONS = {
    "swapped_headers": GOOD_TEXT.replace(
        TRADITIONAL_HEADER, _swap(TRADITIONAL_HEADER, "180 Días", "360 Días")
    ),
    "missing_header": GOOD_TEXT.replace(" 180 Días", ""),
    "missing_cells": GOOD_TEXT.replace(TRADITIONAL_ROW, _row(TRADITIONAL_COLUMNS[1:])),
    "extra_cells": GOOD_TEXT.replace(
        TRADITIONAL_ROW, TRADITIONAL_ROW.replace("De $50", f"{_EXTRA_CELL} De $50")
    ),
    "other_table_title": GOOD_TEXT.replace("Pagaré Tradicional", "Pagaré Negocios Pyme"),
    "other_tier": GOOD_TEXT.replace("De $2 mil a $49 mil", "De $5 mil a $49 mil"),
}


@pytest.mark.parametrize(
    ("product_id", "text"),
    [
        pytest.param(product_id, text, id=f"{product_id}-{name}")
        for product_id, mutations in (
            (DIGITAL_28, _DIGITAL_MUTATIONS),
            (DIGITAL_91, _DIGITAL_MUTATIONS),
            (TRADITIONAL_360, _TRADITIONAL_MUTATIONS),
        )
        for name, text in mutations.items()
    ],
)
def test_swapped_or_missing_columns_hide_bbva_products(product_id: str, text: str) -> None:
    assert text != GOOD_TEXT

    result = _evaluate(product_id, text)

    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.QUOTE_FOUND.value in result.reason_codes


def test_bbva_document_validity_expires() -> None:
    result = _evaluate(DIGITAL_28, GOOD_TEXT, reading_date=date(2027, 2, 3))

    assert result.status is SavingsRateStatus.HIDDEN
    assert SavingsReasonCode.IN_FORCE.value in result.reason_codes


def test_bbva_amounts_are_only_those_the_document_states() -> None:
    for product_id in (DIGITAL_28, DIGITAL_91, TRADITIONAL_360):
        product = _repository_product(product_id)
        assert product.min_amount == Decimal("2000")
        assert product.max_amount == Decimal("49000")
        assert "999" not in f"{product.name} {product.conditions}"


def test_spanish_date_accepts_del_before_the_year() -> None:
    assert parse_spanish_date("02 de Febrero del 2027") == date(2027, 2, 2)
    with pytest.raises(ValueError, match="unrecognized date text"):
        parse_spanish_date("02 de Febrero al 2027")


def _amount_product(
    tier: str, *, minimum: str, maximum: str, conditions: str = "Monto por tramo."
) -> SavingsProduct:
    return SavingsProduct.model_validate(
        {
            "id": "pagare_demo",
            "institution_id": "bank_uno",
            "name": "Pagaré Demo",
            "conditions": conditions,
            "min_amount": minimum,
            "max_amount": maximum,
            "rate_kind": "fija",
            "compounding": "monthly",
            "source_url": "https://bank.test/page",
            "format": "html",
            "pattern": tier + r" (?P<rate>[0-9]{1,2}\.[0-9]{2})%",
            "context_fingerprints": {"pattern": "0" * 64},
        }
    )


def test_number_followed_by_mil_is_thousands() -> None:
    product = _amount_product(
        r"De \$2 mil a \$49 mil",
        minimum="2000",
        maximum="49000",
        conditions="Monto de $2 mil a $49 mil.",
    )

    assert product.min_amount == Decimal("2000")
    assert product.max_amount == Decimal("49000")


def test_number_followed_by_mil_is_no_longer_the_bare_number() -> None:
    with pytest.raises(ValueError, match="min_amount 2 is not a literal"):
        _amount_product(r"De \$2 mil a \$49 mil", minimum="2", maximum="49000")


def test_condition_with_mil_needs_the_same_thousands_in_evidence() -> None:
    with pytest.raises(ValueError, match="condition number 3 mil"):
        _amount_product(
            r"De \$2 mil a \$49 mil",
            minimum="2000",
            maximum="49000",
            conditions="Monto desde $3 mil.",
        )


@pytest.mark.parametrize(
    "tier",
    [
        r"De \$2 miles",
        r"De \$2 millones",
        r"De \$2 millón",
        r"De \$2 mil millones",
        r"De \$2 mxn",
        r"De \$2 k",
        r"De \$2 pesos mil",
        r"De \$2, mil",
        r"De mil \$2",
        r"De \$2mil",
    ],
)
def test_other_words_do_not_mean_thousands(tier: str) -> None:
    with pytest.raises(ValueError, match="min_amount 2000 is not a literal"):
        _amount_product(tier, minimum="2000", maximum="2000")
