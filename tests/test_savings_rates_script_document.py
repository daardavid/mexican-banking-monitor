"""A rate document whose fixed address only the official page's script names.

Every page, script, and document here is synthetic.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from mx_bank_monitor.cli import app
from mx_bank_monitor.config import load_savings_rates_document
from mx_bank_monitor.config.savings_models import (
    SavingsCompounding,
    SavingsInstitution,
    SavingsInstitutionKind,
    SavingsProduct,
    SavingsRateKind,
    SavingsRatesDocument,
    SavingsSourceFormat,
)
from mx_bank_monitor.domain.savings_rates import (
    ProductHistory,
    PublishedValue,
    SavingsState,
    context_fingerprint_for_passage,
    normalize_text,
)
from mx_bank_monitor.ingestion.savings_rates import (
    PoliteHttpReader,
    SavingsRatesRun,
    format_report,
    reading_json,
    run_savings_rates,
    state_json,
)

TODAY = date(2026, 12, 29)
SOURCE = "https://bank.test/tasas"
SCRIPT = "https://assets.bank-cdn.test/js/vendors.0a1b2c3d.js"
DOCUMENT = "https://docs.bank-cdn.test/uploads/tasas_0f0f.json"
SCRIPT_PATTERN = r"https://assets\.bank-cdn\.test/js/vendors\.[0-9a-f]{8}\.js"
SECRET = "SYNTHETIC-KEY-MUST-NOT-LEAK"
SCRIPT_BODY = f'var k="{SECRET}";fetch("{DOCUMENT}");'
JSON_BODY = '{"min": 10, "30 dias": [6.00, 6.17, 2.18]}'
RATE_PATTERN = (
    r'\{"min": 10, "30 dias": \[(?P<rate>[0-9]{1,2}\.[0-9]{2}), '
    r"(?P<gat_nominal>[0-9]{1,2}\.[0-9]{2}), (?P<gat_real>[0-9]{1,2}\.[0-9]{2})\]\}"
)

Handler = Callable[[httpx.Request], httpx.Response]


def _fingerprint() -> str:
    value = context_fingerprint_for_passage(normalize_text(JSON_BODY), RATE_PATTERN)
    assert value is not None
    return value


def _institution(**changes: object) -> SavingsInstitution:
    values: dict[str, object] = {
        "id": "bank_uno",
        "name": "Banco Uno",
        "kind": SavingsInstitutionKind.SOFIPO,
        "official_domains": ("bank.test",),
        "official_asset_domains": ("assets.bank-cdn.test", "docs.bank-cdn.test"),
        "public_url": "https://bank.test/",
    }
    values.update(changes)
    return SavingsInstitution.model_validate(values)


def _product(**changes: object) -> SavingsProduct:
    values: dict[str, object] = {
        "id": "plazo_30",
        "institution_id": "bank_uno",
        "name": "Plazo 30",
        "term_days": 30,
        "conditions": "Plazo 30 días; monto mínimo $10.",
        "min_amount": "10",
        "rate_kind": SavingsRateKind.FIJA,
        "compounding": SavingsCompounding.AT_TERM,
        "source_url": SOURCE,
        "format": SavingsSourceFormat.HTML,
        "pattern": RATE_PATTERN,
        "context_fingerprints": {"pattern": _fingerprint()},
        "script_document": {"url": DOCUMENT, "script_pattern": SCRIPT_PATTERN},
    }
    values.update(changes)
    return SavingsProduct.model_validate(values)


def _document(*products: SavingsProduct) -> SavingsRatesDocument:
    return SavingsRatesDocument(
        schema_version=2,
        institutions=(_institution(),),
        products=products or (_product(),),
    )


def _page(*scripts: str) -> str:
    tags = "".join(f'<script src="{src}"></script>' for src in scripts)
    preload = f'<link href="{SCRIPT}" rel="preload" as="script">'
    return f'<html><head>{preload}</head><body><div id="app"></div>{tags}</body></html>'


def _site(
    *,
    page: str | None = None,
    script: str = SCRIPT_BODY,
    overrides: dict[str, Callable[[], httpx.Response]] | None = None,
) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if overrides and url in overrides:
            return overrides[url]()
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if url == SOURCE:
            return httpx.Response(200, text=_page(SCRIPT) if page is None else page)
        if url == SCRIPT:
            return httpx.Response(200, text=script)
        if url == DOCUMENT:
            return httpx.Response(200, content=JSON_BODY.encode("utf-8"))
        raise AssertionError(f"unexpected request {url}")

    return handler


def _run(
    handler: Handler,
    *,
    document: SavingsRatesDocument | None = None,
    previous: SavingsState | None = None,
    max_page_bytes: int = 100_000,
) -> tuple[SavingsRatesRun, list[str]]:
    calls: list[str] = []

    def recording(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return handler(request)

    with PoliteHttpReader(
        transport=httpx.MockTransport(recording),
        request_pause_seconds=0.0,
        max_page_bytes=max_page_bytes,
    ) as reader:
        run = run_savings_rates(
            document or _document(), reader, previous or SavingsState(), False, TODAY
        )
    return run, calls


def _assert_hidden(run: SavingsRatesRun, *codes: str) -> str:
    evaluation = run.evaluations["plazo_30"]
    assert run.payload["tasas"] == []
    assert set(codes) <= set(evaluation.reason_codes), evaluation.reason_codes
    assert evaluation.next_history.withdrawn is True
    detail = evaluation.detail or ""
    assert detail
    assert "https://" not in detail
    return detail


def _outputs(run: SavingsRatesRun) -> str:
    return "\n".join(
        (
            str(run.payload),
            state_json(run.state),
            reading_json(run.document, run.evaluations, TODAY),
            format_report(run.document, run.evaluations),
        )
    )


def test_success_publishes_and_never_sends_the_script_or_document_address() -> None:
    run, calls = _run(_site())

    entry = run.payload["tasas"][0]  # type: ignore[index]
    assert entry["tasa_anual_pct"] == "6.00"
    assert entry["gat_nominal_pct"] == "6.17"
    assert entry["url"] == SOURCE
    # Two readings: each one walks the whole chain again.
    assert calls.count(SOURCE) == calls.count(SCRIPT) == calls.count(DOCUMENT) == 2
    outputs = _outputs(run)
    assert SECRET not in outputs
    assert SCRIPT not in outputs
    assert DOCUMENT not in outputs


def test_products_sharing_the_script_download_it_once_per_reading() -> None:
    run, calls = _run(_site(), document=_document(_product(), _product(id="otro")))

    assert len(run.payload["tasas"]) == 2  # type: ignore[arg-type]
    assert calls.count(SCRIPT) == calls.count(DOCUMENT) == 2


def test_script_missing_hides_without_reading_the_document() -> None:
    run, calls = _run(_site(page=_page()))

    assert "no script" in _assert_hidden(run, "script_document")
    assert SCRIPT not in calls
    assert DOCUMENT not in calls


def test_two_matching_scripts_hide() -> None:
    other = "https://assets.bank-cdn.test/js/vendors.ffffffff.js"
    run, calls = _run(_site(page=_page(SCRIPT, other)))

    assert "2 scripts" in _assert_hidden(run, "script_document")
    assert SCRIPT not in calls
    assert DOCUMENT not in calls


def test_the_pattern_must_match_the_whole_script_address() -> None:
    run, calls = _run(_site(page=_page(f"{SCRIPT}.map")))

    _assert_hidden(run, "script_document")
    assert DOCUMENT not in calls


@pytest.mark.parametrize(
    "body",
    [
        'fetch("https://docs.bank-cdn.test/uploads/tasas_new.json")',
        f'fetch("{DOCUMENT}.bak")',
        f'fetch("{DOCUMENT}?v=2")',
        f"// {DOCUMENT}",
    ],
)
def test_script_no_longer_naming_the_exact_document_hides(body: str) -> None:
    run, calls = _run(_site(script=body))

    assert "does not name" in _assert_hidden(run, "script_document")
    assert DOCUMENT not in calls


def test_undeclared_script_domain_is_never_requested() -> None:
    src = "https://cdn.undeclared.test/js/vendors.0a1b2c3d.js"
    product = _product(
        script_document={
            "url": DOCUMENT,
            "script_pattern": r"https://cdn\.undeclared\.test/js/vendors\.[0-9a-f]{8}\.js",
        }
    )
    run, calls = _run(_site(page=_page(src)), document=_document(product))

    _assert_hidden(run, "official_domain", "script_document")
    assert all("undeclared" not in call for call in calls)


def test_undeclared_document_domain_is_a_configuration_error() -> None:
    product = _product(
        script_document={
            "url": "https://cdn.undeclared.test/tasas.json",
            "script_pattern": SCRIPT_PATTERN,
        }
    )
    with pytest.raises(ValidationError, match="script_document"):
        _document(product)


def test_document_on_an_official_page_domain_is_rejected() -> None:
    product = _product(
        script_document={"url": "https://bank.test/t.json", "script_pattern": SCRIPT_PATTERN}
    )
    with pytest.raises(ValidationError, match="script_document"):
        _document(product)


@pytest.mark.parametrize("target", ["https://cdn.undeclared.test/x", "https://bank.test/x"])
def test_document_redirect_off_the_asset_domains_hides(target: str) -> None:
    redirect = {DOCUMENT: lambda: httpx.Response(302, headers={"location": target})}
    run, calls = _run(_site(overrides=redirect))

    _assert_hidden(run, "redirect_outside_official_domain", "script_document")
    assert target not in calls


def test_script_redirect_to_an_undeclared_domain_hides() -> None:
    target = "https://cdn.undeclared.test/x.js"
    redirect = {SCRIPT: lambda: httpx.Response(302, headers={"location": target})}
    run, calls = _run(_site(overrides=redirect))

    _assert_hidden(run, "redirect_outside_official_domain", "script_document")
    assert target not in calls
    assert DOCUMENT not in calls


@pytest.mark.parametrize("url", [SCRIPT, DOCUMENT])
def test_robots_is_obeyed_on_the_script_and_document_hosts(url: str) -> None:
    robots = f"https://{httpx.URL(url).host}/robots.txt"
    denied = {robots: lambda: httpx.Response(200, text="User-agent: *\nDisallow: /\n")}
    run, calls = _run(_site(overrides=denied))

    _assert_hidden(run, "robots_disallowed", "script_document")
    assert url not in calls
    assert url not in _outputs(run)


def test_script_over_the_size_cap_hides() -> None:
    run, calls = _run(_site(script=SCRIPT_BODY + " " * 2_000), max_page_bytes=1_000)

    _assert_hidden(run, "too_large", "script_document")
    assert DOCUMENT not in calls


def test_a_failure_on_only_one_reading_hides() -> None:
    bodies = iter([SCRIPT_BODY, "nothing here"])
    changing = {SCRIPT: lambda: httpx.Response(200, text=next(bodies))}
    run, _ = _run(_site(overrides=changing))

    _assert_hidden(run, "script_document", "two_readings")


def _published_history() -> SavingsState:
    previous = PublishedValue(
        rate=Decimal("6.00"),
        gat_nominal=Decimal("6.17"),
        gat_real=Decimal("2.18"),
        quote="synthetic",
        reading_date=TODAY - timedelta(days=1),
        sha256="a" * 64,
        expiry=TODAY + timedelta(days=5),
        valid_until=None,
    )
    return SavingsState(products={"plazo_30": ProductHistory(last_published=previous)})


@pytest.mark.parametrize("url", [SOURCE, SCRIPT, DOCUMENT])
def test_an_outage_anywhere_in_the_chain_does_not_reuse_the_previous_rate(url: str) -> None:
    run, _ = _run(
        _site(overrides={url: lambda: httpx.Response(503)}),
        previous=_published_history(),
    )

    _assert_hidden(run, "unreachable", "script_document")
    assert run.state.products["plazo_30"].last_published is not None


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"format": "json"}, "html"),
        ({"discover_link": {"pattern": "x"}}, "discover_link"),
        (
            {
                "link_only": True,
                "link_only_reason": "x",
                "pattern": None,
                "context_fingerprints": None,
            },
            "script_document",
        ),
        (
            {"script_document": {"url": DOCUMENT, "script_pattern": "https://.*"}},
            "unbounded",
        ),
        (
            {
                "script_document": {
                    "url": "https://docs.bank-cdn.test/page",
                    "script_pattern": SCRIPT_PATTERN,
                }
            },
            "json or .pdf",
        ),
    ],
)
def test_invalid_script_document_configuration(changes: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _product(**changes)


def test_context_review_reads_the_document_and_never_prints_the_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mx_bank_monitor.cli as cli

    def reader() -> PoliteHttpReader:
        return PoliteHttpReader(transport=httpx.MockTransport(_site()), request_pause_seconds=0.0)

    monkeypatch.setattr(cli, "PoliteHttpReader", reader)
    monkeypatch.setattr(cli, "load_savings_rates_document", lambda *_, **__: _document())

    result = CliRunner().invoke(app, ["savings-rates-context", "--config-dir", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert _fingerprint() in result.output
    assert SECRET not in result.output


def test_repository_kubo_products_read_a_synthetic_file_of_the_same_shape() -> None:
    root = Path(__file__).resolve().parents[1]
    loaded = load_savings_rates_document(root / "config" / "savings_rates.yml")
    kubo = loaded.institution_by_id("kubo")
    assert kubo.official_asset_domains == (
        "strapi.kubofinanciero.cloud",
        "d2jh791n4zbkwu.cloudfront.net",
    )
    products = {item.id: item for item in loaded.products_for("kubo")}
    thirty = products["kubo_kubo_plazofijo_30_dias"]
    assert thirty.script_document is not None
    for other in (
        "kubo_kubo_plazofijo_3_meses_90_dias",
        "kubo_kubo_plazofijo_1_ano_365_dias",
    ):
        assert products[other].script_document == thirty.script_document

    script_url = "https://d2jh791n4zbkwu.cloudfront.net/js/chunk-vendors.00000000.js"
    filler = "[1.00, 1.00, 1.00]"
    keys_after = ("60 dias", "3 meses", "6 meses", "1 año", "2 años", "3 años", "4 años")
    # Distinct values, so a product reading a neighbouring term would be seen.
    own = {"3 meses": "[7.00, 7.19, 3.17]", "1 año": "[8.00, 8.00, 3.90]"}
    body = (
        '{ "calculationDate": "1 de enero de 2026", "validityDate": "1 de abril de 2027", '
        '"minimumInvestmentTerm": "1 día", "rates": [ { "minAmount": 50.0, '
        '"maxAmount": 1000000000.0, "rates": { '
        f'"1 dia": {filler}, "7 dias": {filler}, "30 dias": [6.00, 6.17, 2.18], '
        + ", ".join(f'"{key}": {own.get(key, filler)}' for key in keys_after)
        + " } } ] }"
    )
    pages = {
        thirty.source_url: _page(script_url),
        script_url: f'"{thirty.script_document.url}"',
        thirty.script_document.url: body,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, content=pages[str(request.url)].encode("utf-8"))

    only_kubo = SavingsRatesDocument(
        schema_version=2, institutions=(kubo,), products=tuple(products.values())
    )
    run, _ = _run(handler, document=only_kubo)

    rates = {item["id"]: Decimal(item["tasa_anual_pct"]) for item in run.payload["tasas"]}  # type: ignore
    assert rates == {
        thirty.id: Decimal("6.00"),
        "kubo_kubo_plazofijo_3_meses_90_dias": Decimal("7.00"),
        "kubo_kubo_plazofijo_1_ano_365_dias": Decimal("8.00"),
    }
    assert run.payload["tasas"][0]["vence_el"] == "2027-01-08"  # type: ignore[index]
    assert run.evaluations[thirty.id].valid_until == date(2027, 4, 1)

    # A second tier would make "the whole file's minimum" false.
    pages[thirty.script_document.url] = body.replace(
        " } } ] }", ' } }, { "minAmount": 5000.0, "rates": {} } ] }'
    )
    two_tiers, _ = _run(handler, document=only_kubo)
    assert two_tiers.payload["tasas"] == []


@pytest.mark.parametrize(
    ("term_days", "label", "accepted"),
    [
        (90, "3 meses", True),
        (365, "1 año", True),
        (91, "3 meses", False),
        (360, "1 año", False),
        (90, "13 meses", False),
    ],
)
def test_month_and_year_labels_stand_only_for_their_exact_term(
    term_days: int, label: str, accepted: bool
) -> None:
    repo = load_savings_rates_document(
        Path(__file__).resolve().parents[1] / "config" / "savings_rates.yml"
    )
    base = next(p for p in repo.products if p.id == "kubo_kubo_plazofijo_3_meses_90_dias")
    assert base.pattern is not None
    data = base.model_dump()
    data["term_days"] = term_days
    data["pattern"] = base.pattern.replace('"1 año"', '"otro"').replace('"3 meses"', f'"{label}"')
    data["conditions"] = "Tasa anual."
    if accepted:
        SavingsProduct.model_validate(data)
    else:
        with pytest.raises(ValueError, match="term_days"):
            SavingsProduct.model_validate(data)
