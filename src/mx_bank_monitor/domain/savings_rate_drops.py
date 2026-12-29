"""Pure comparison of advertised savings-rate publications and drop reports.

A drop is a product that was published in the previous reading, or that is still
listed from an earlier drop, and that is not published now. Products that were
never published are not drops. The first run has no previous reading, so it
reports no drops.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from mx_bank_monitor.domain.savings_rates import (
    ProductEvaluation,
    SavingsRateStatus,
    SavingsReasonCode,
    SavingsState,
    parse_previous_state,
)

DROP_ISSUE_LABEL = "savings-rate-drop"
DROP_ISSUE_MARKER = "<!-- savings-rate-drop-report -->"
DROP_ISSUE_TITLE = "Tasas de ahorro: productos que dejaron de publicarse"
READING_SCHEMA_VERSION = 1
DROPS_SCHEMA_VERSION = 1

_CAUSE_EXPLANATIONS: dict[str, str] = {
    "official_domain": "La página final no quedó en un dominio oficial de la institución.",
    "quote_found": "No se encontró una sola cita clara de la tasa en la página oficial.",
    "in_force": "La vigencia publicada de la tasa ya terminó.",
    "context_changed": "El texto cercano a la tasa cambió y hay que revisar la evidencia.",
    "warning_text": "Cerca de la tasa apareció un aviso de término, promoción o condición nueva.",
    "gat_matches": "La GAT publicada no coincide con la tasa o la inflación implícita.",
    "confirmed_by_second_method": "No hubo una segunda confirmación oficial de la misma tasa.",
    "two_readings": "Las dos lecturas de la misma ejecución no coincidieron.",
    "plausible": "La tasa leída quedó fuera del rango plausible.",
    "large_change": (
        "El cambio respecto de la última tasa publicada es grande y espera confirmación."
    ),
    "freshness": "La última tasa buena venció y no se pudo renovar a tiempo.",
    "link_only": "El producto quedó solo con enlace a la página oficial.",
    "unreachable": "No se pudo conectar con la página oficial.",
    "blocked": "El sitio bloqueó la lectura automática.",
    "robots_disallowed": (
        "El archivo robots.txt no permitió leer la página, o no se pudo obtener."
    ),
    "redirect_outside_official_domain": (
        "La página redirigió fuera de los dominios oficiales."
    ),
    "redirect_loop": "La página oficial entró en un ciclo de redirecciones.",
    "too_large": "La página oficial superó el tamaño máximo permitido.",
    "invalid_content": "El contenido de la página oficial no se pudo leer.",
    "http_error": "La página oficial respondió con un error HTTP.",
    "previous_state_unreadable": (
        "El estado anterior no se pudo leer; el valor espera confirmación."
    ),
    "script_document": (
        "No se pudo confirmar, desde la página oficial y su script, el documento de tasas."
    ),
    "held": "La tasa quedó retenida y no se publicó.",
    "hidden": "La tasa quedó oculta y no se publicó.",
}


@dataclass(frozen=True)
class ProductReading:
    product_id: str
    institution: str
    product: str
    url: str
    published: bool
    reason_codes: tuple[str, ...]
    detail: str | None


@dataclass(frozen=True)
class DroppedProduct:
    product_id: str
    institution: str
    product: str
    url: str
    cause_code: str
    explanation: str
    detail: str | None


def explanation_for_cause(cause_code: str, detail: str | None = None) -> str:
    parts = [part for part in cause_code.split(",") if part]
    texts = [
        _CAUSE_EXPLANATIONS.get(part, "La tasa no se publicó en esta lectura.") for part in parts
    ]
    explanation = " ".join(dict.fromkeys(texts)) or "La tasa no se publicó en esta lectura."
    if detail:
        return f"{explanation} Detalle técnico: {detail}."
    return explanation


def public_detail(evaluation: ProductEvaluation) -> str | None:
    """Detail safe for a public report.

    Only the robots.txt and script_document causes are kept: other details can quote
    text from the bank's page.  Script chain details carry no page text or addresses.
    """
    if not {
        SavingsReasonCode.ROBOTS_DISALLOWED.value,
        SavingsReasonCode.SCRIPT_DOCUMENT.value,
    } & set(evaluation.reason_codes):
        return None
    return " ".join(evaluation.detail.split()) if evaluation.detail else None


def compare_savings_rate_drops(
    *,
    previous_readings: Mapping[str, ProductReading],
    previous_drops: Sequence[DroppedProduct],
    current_readings: Mapping[str, ProductReading],
    first_run: bool,
) -> tuple[DroppedProduct, ...]:
    if first_run:
        return ()
    previous_drop_by_id = {item.product_id: item for item in previous_drops}
    previously_published = {
        product_id
        for product_id, reading in previous_readings.items()
        if reading.published
    }
    candidates = previously_published | set(previous_drop_by_id)
    drops: list[DroppedProduct] = []
    for product_id in sorted(candidates):
        current = current_readings.get(product_id)
        # Every configured product is in the current reading; absent means it was removed.
        if current is None or current.published:
            continue
        previous_drop = previous_drop_by_id.get(product_id)
        if current.reason_codes:
            cause_code = ",".join(current.reason_codes)
            detail = current.detail
        elif previous_drop is not None:
            cause_code = previous_drop.cause_code
            detail = previous_drop.detail
        else:
            cause_code = "hidden"
            detail = current.detail
        drops.append(
            DroppedProduct(
                product_id=product_id,
                institution=current.institution,
                product=current.product,
                url=current.url,
                cause_code=cause_code,
                explanation=explanation_for_cause(cause_code, detail),
                detail=detail,
            )
        )
    return tuple(drops)


def render_drop_report_markdown(drops: Sequence[DroppedProduct]) -> str:
    lines = [
        DROP_ISSUE_MARKER,
        "# Tasas de ahorro que dejaron de publicarse",
        "",
    ]
    if not drops:
        lines.append("Ahora no hay productos caídos.")
        lines.append("")
        return "\n".join(lines)
    lines.append(
        "Estos productos se publicaron antes y ahora no aparecen en la lectura. "
        "Siguen en esta lista hasta que vuelvan a publicarse."
    )
    lines.append("")
    for drop in drops:
        lines.append(f"## {drop.institution} — {drop.product}")
        lines.append("")
        lines.append(f"- Causa: `{drop.cause_code}`")
        if drop.detail:
            lines.append(f"- Detalle: {drop.detail}")
        lines.append(f"- Explicación: {drop.explanation}")
        lines.append(f"- Página oficial: {drop.url}")
        lines.append("")
    return "\n".join(lines)


def decide_drop_issue_action(
    *, open_issue_numbers: Sequence[int], drop_count: int
) -> str:
    if len(open_issue_numbers) > 1:
        raise ValueError("expected exactly one open savings-rate drop issue")
    if drop_count < 0:
        raise ValueError("drop_count must not be negative")
    if drop_count == 0:
        return "close" if open_issue_numbers else "none"
    if not open_issue_numbers:
        return "create"
    return "edit"


def reading_to_dict(
    generated: str, products: Mapping[str, ProductReading]
) -> dict[str, object]:
    payload_products: dict[str, object] = {}
    for product_id in sorted(products):
        reading = products[product_id]
        payload_products[product_id] = {
            "institucion": reading.institution,
            "producto": reading.product,
            "url": reading.url,
            "published": reading.published,
            "reason_codes": list(reading.reason_codes),
            "detail": reading.detail,
        }
    return {
        "schema_version": READING_SCHEMA_VERSION,
        "generado": generated,
        "products": payload_products,
    }


def drops_to_dict(drops: Sequence[DroppedProduct]) -> dict[str, object]:
    return {
        "schema_version": DROPS_SCHEMA_VERSION,
        "drops": [
            {
                "id": drop.product_id,
                "institucion": drop.institution,
                "producto": drop.product,
                "url": drop.url,
                "causa": drop.cause_code,
                "explicacion": drop.explanation,
                "detalle": drop.detail,
            }
            for drop in drops
        ],
    }


def _require_object(payload: object, label: str) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must be an object")
    return payload


def parse_reading_snapshot(payload: object) -> dict[str, ProductReading]:
    root = _require_object(payload, "reading")
    if root.get("schema_version") != READING_SCHEMA_VERSION:
        raise ValueError("unsupported reading schema_version")
    raw_products = root.get("products")
    if not isinstance(raw_products, dict):
        raise ValueError("reading products must be an object")
    products: dict[str, ProductReading] = {}
    for product_id, raw in raw_products.items():
        if not isinstance(product_id, str) or not product_id:
            raise ValueError("reading product id must be a non-empty string")
        item = _require_object(raw, f"reading product {product_id}")
        institution = item.get("institucion")
        product = item.get("producto")
        url = item.get("url")
        published = item.get("published")
        reason_codes = item.get("reason_codes")
        detail = item.get("detail")
        if not isinstance(institution, str) or not isinstance(product, str):
            raise ValueError(f"reading product {product_id} names must be strings")
        if not isinstance(url, str):
            raise ValueError(f"reading product {product_id} url must be a string")
        if not isinstance(published, bool):
            raise ValueError(f"reading product {product_id} published must be a boolean")
        if not isinstance(reason_codes, list) or not all(
            isinstance(code, str) for code in reason_codes
        ):
            raise ValueError(f"reading product {product_id} reason_codes must be strings")
        if detail is not None and not isinstance(detail, str):
            raise ValueError(f"reading product {product_id} detail must be a string or null")
        products[product_id] = ProductReading(
            product_id=product_id,
            institution=institution,
            product=product,
            url=url,
            published=published,
            reason_codes=tuple(reason_codes),
            detail=detail,
        )
    return products


def parse_drops_snapshot(payload: object) -> tuple[DroppedProduct, ...]:
    root = _require_object(payload, "drops")
    if root.get("schema_version") != DROPS_SCHEMA_VERSION:
        raise ValueError("unsupported drops schema_version")
    raw_drops = root.get("drops")
    if not isinstance(raw_drops, list):
        raise ValueError("drops must be a list")
    drops: list[DroppedProduct] = []
    for index, raw in enumerate(raw_drops):
        item = _require_object(raw, f"drops[{index}]")
        product_id = item.get("id")
        institution = item.get("institucion")
        product = item.get("producto")
        url = item.get("url")
        cause = item.get("causa")
        explanation = item.get("explicacion")
        detail = item.get("detalle")
        if not isinstance(product_id, str) or not product_id:
            raise ValueError(f"drops[{index}] id must be a non-empty string")
        if not all(isinstance(value, str) for value in (institution, product, url, cause)):
            raise ValueError(f"drops[{index}] text fields must be strings")
        if explanation is not None and not isinstance(explanation, str):
            raise ValueError(f"drops[{index}] explicacion must be a string or null")
        if detail is not None and not isinstance(detail, str):
            raise ValueError(f"drops[{index}] detalle must be a string or null")
        cause_code = str(cause)
        drops.append(
            DroppedProduct(
                product_id=product_id,
                institution=str(institution),
                product=str(product),
                url=str(url),
                cause_code=cause_code,
                explanation=(
                    explanation
                    if isinstance(explanation, str)
                    else explanation_for_cause(
                    cause_code, detail if isinstance(detail, str) else None
                )
                ),
                detail=detail if isinstance(detail, str) else None,
            )
        )
    return tuple(drops)


def readings_from_rates_payload(payload: object) -> dict[str, ProductReading]:
    """Build a partial previous reading from rates.json published ids."""
    root = _require_object(payload, "rates")
    raw_tasas = root.get("tasas")
    if not isinstance(raw_tasas, list):
        raise ValueError("rates tasas must be a list")
    products: dict[str, ProductReading] = {}
    for index, raw in enumerate(raw_tasas):
        item = _require_object(raw, f"tasas[{index}]")
        product_id = item.get("id")
        institution = item.get("institucion")
        product = item.get("producto")
        url = item.get("url")
        if not isinstance(product_id, str) or not product_id:
            raise ValueError(f"tasas[{index}] id must be a non-empty string")
        if not all(isinstance(value, str) for value in (institution, product, url)):
            raise ValueError(f"tasas[{index}] text fields must be strings")
        products[product_id] = ProductReading(
            product_id=product_id,
            institution=str(institution),
            product=str(product),
            url=str(url),
            published=True,
            reason_codes=(),
            detail=None,
        )
    return products


def readings_from_previous_state(
    state: SavingsState,
    current_readings: Mapping[str, ProductReading],
) -> dict[str, ProductReading]:
    products: dict[str, ProductReading] = {}
    for product_id, history in state.products.items():
        current = current_readings.get(product_id)
        published = history.last_published is not None and not history.withdrawn
        products[product_id] = ProductReading(
            product_id=product_id,
            institution=current.institution if current is not None else product_id,
            product=current.product if current is not None else product_id,
            url=current.url if current is not None else "",
            published=published,
            reason_codes=(),
            detail=None,
        )
    return products


def load_json_file(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def load_previous_state_for_drops(path: Path) -> SavingsState:
    return parse_previous_state(load_json_file(path))


def snapshot_from_evaluations(
    *,
    products: Sequence[tuple[str, str, str, str]],
    evaluations: Mapping[str, ProductEvaluation],
) -> dict[str, ProductReading]:
    """Build a reading snapshot.

    ``products`` items are ``(product_id, institution, product, url)``.
    """
    readings: dict[str, ProductReading] = {}
    for product_id, institution, product, url in products:
        evaluation = evaluations[product_id]
        readings[product_id] = ProductReading(
            product_id=product_id,
            institution=institution,
            product=product,
            url=url,
            published=evaluation.status is SavingsRateStatus.PUBLISHED,
            reason_codes=evaluation.reason_codes,
            detail=public_detail(evaluation),
        )
    return readings
