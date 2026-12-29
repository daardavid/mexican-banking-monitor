from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from mx_bank_monitor import cli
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
    FetchedPage,
    PageFailure,
    SavingsReasonCode,
    SavingsState,
    context_fingerprint_for_passage,
)
from mx_bank_monitor.ingestion.savings_rates import (
    PageRequest,
    PoliteHttpReader,
    SavedPagesReader,
    SavingsRatesError,
    build_page_requests,
    decode_content,
    decode_page,
    format_from_url,
    looks_like_challenge,
    run_savings_rates,
)

runner = CliRunner()
UA_PREFIX = "mx-bank-monitor/0.1"


def _reader(
    handler: object,
    **kwargs: object,
) -> tuple[PoliteHttpReader, list[tuple[str, str, str]], list[float]]:
    calls: list[tuple[str, str, str]] = []
    sleeps: list[float] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(
            (
                request.method,
                str(request.url),
                request.headers.get("user-agent", ""),
            )
        )
        return handler(request)  # type: ignore[operator]

    pause = float(kwargs.pop("request_pause_seconds", 0.5))  # type: ignore[arg-type]
    reader = PoliteHttpReader(
        transport=httpx.MockTransport(wrapped),
        sleeper=sleeps.append,
        request_pause_seconds=pause,
        **kwargs,  # type: ignore[arg-type]
    )
    return reader, calls, sleeps


def _request(url: str = "https://bank.test/page") -> dict[str, PageRequest]:
    return {
        url: PageRequest(
            url=url,
            format=SavingsSourceFormat.HTML,
            official_domains=("bank.test",),
        )
    }


def _path_calls(calls: list[tuple[str, str, str]]) -> list[str]:
    return [httpx.URL(call[1]).path for call in calls]


def _html(text: str, status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(
        status,
        text=f"<html><body>{text}</body></html>",
        headers={"content-type": "text/html", **headers},
    )


def test_robots_404_allows_page_and_pauses_between_same_host_requests() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return _html("Pagina visible")

    reader, calls, sleeps = _reader(handler)
    try:
        result = reader.fetch_pass(_request(), 1)
    finally:
        reader.close()
    page = result["https://bank.test/page"]
    assert isinstance(page, FetchedPage)
    assert page.text == "Pagina visible"
    assert _path_calls(calls) == ["/robots.txt", "/page"]
    assert sleeps == [0.5]
    assert all(call[2].startswith(UA_PREFIX) for call in calls)


@pytest.mark.parametrize("robots_status", [401, 403, 500, 503])
def test_robots_unavailable_or_forbidden_blocks_reading(robots_status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(robots_status)
        raise AssertionError("page must not be requested when robots fails")

    reader, calls, _ = _reader(handler)
    try:
        result = reader.fetch_pass(_request(), 1)
    finally:
        reader.close()
    page = result["https://bank.test/page"]
    assert isinstance(page, PageFailure)
    assert page.code == SavingsReasonCode.ROBOTS_DISALLOWED.value
    assert f"HTTP {robots_status}" in page.detail
    assert _path_calls(calls) == ["/robots.txt"]


def test_robots_unreachable_blocks_reading() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    reader, calls, _ = _reader(handler)
    try:
        result = reader.fetch_pass(_request(), 1)
    finally:
        reader.close()
    page = result["https://bank.test/page"]
    assert isinstance(page, PageFailure)
    assert page.code == SavingsReasonCode.ROBOTS_DISALLOWED.value
    assert "ConnectError" in page.detail
    assert _path_calls(calls) == ["/robots.txt"]


def test_robots_disallow_rule_is_respected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(
                200,
                text="User-agent: *\nDisallow: /page\n",
                headers={"content-type": "text/plain"},
            )
        raise AssertionError("disallowed page must not be requested")

    reader, calls, _ = _reader(handler)
    try:
        result = reader.fetch_pass(_request(), 1)
    finally:
        reader.close()
    page = result["https://bank.test/page"]
    assert isinstance(page, PageFailure)
    assert page.code == SavingsReasonCode.ROBOTS_DISALLOWED.value
    assert _path_calls(calls) == ["/robots.txt"]


def test_redirect_inside_official_domains_is_followed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/old":
            return httpx.Response(302, headers={"location": "/new"})
        if request.url.path == "/new":
            return _html("Destino")
        raise AssertionError(f"unexpected {request.url}")

    reader, calls, _ = _reader(handler, request_pause_seconds=0.0)
    try:
        result = reader.fetch_pass(_request("https://bank.test/old"), 1)
    finally:
        reader.close()
    page = result["https://bank.test/old"]
    assert isinstance(page, FetchedPage)
    assert page.final_url == "https://bank.test/new"
    assert page.text == "Destino"
    assert _path_calls(calls) == ["/robots.txt", "/old", "/new"]


def test_discovered_asset_document_redirect_stays_on_declared_asset_host() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if host == "bank.test" and request.url.path == "/producto":
            return _html(
                '<html><body>Producto <a href="https://assets.bank-cdn.test/folleto.pdf">'
                "Folleto</a></body></html>"
            )
        if host == "assets.bank-cdn.test" and request.url.path == "/folleto.pdf":
            return httpx.Response(
                302, headers={"location": "https://assets.bank-cdn.test/files/folleto.pdf"}
            )
        if host == "assets.bank-cdn.test" and request.url.path == "/files/folleto.pdf":
            return httpx.Response(
                200,
                content=_minimal_pdf(
                    "Producto Demo Tasa anual 7.50% GAT nominal 7.76% GAT real 3.84%"
                ),
                headers={"content-type": "application/pdf"},
            )
        raise AssertionError(f"unexpected {request.url}")

    reader, calls, _ = _reader(handler, request_pause_seconds=0.0)
    try:
        landing = reader.fetch_pass(
            {
                "https://bank.test/producto": PageRequest(
                    url="https://bank.test/producto",
                    format=SavingsSourceFormat.HTML,
                    official_domains=("bank.test",),
                )
            },
            1,
        )["https://bank.test/producto"]
        assert isinstance(landing, FetchedPage)
        document = reader.fetch_pass(
            {
                "https://assets.bank-cdn.test/folleto.pdf": PageRequest(
                    url="https://assets.bank-cdn.test/folleto.pdf",
                    format=SavingsSourceFormat.PDF,
                    official_domains=("bank.test", "assets.bank-cdn.test"),
                )
            },
            1,
        )["https://assets.bank-cdn.test/folleto.pdf"]
    finally:
        reader.close()
    assert isinstance(document, FetchedPage)
    assert document.final_url == "https://assets.bank-cdn.test/files/folleto.pdf"
    assert "Tasa anual 7.50%" in document.text
    assert any(call[1].startswith("https://assets.bank-cdn.test/robots.txt") for call in calls)


def test_source_page_redirect_to_asset_domain_is_blocked_before_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.host == "bank.test" and request.url.path == "/old":
            return httpx.Response(
                302, headers={"location": "https://assets.bank-cdn.test/page"}
            )
        raise AssertionError(f"asset redirect must not be requested: {request.url}")

    reader, calls, _ = _reader(handler, request_pause_seconds=0.0)
    try:
        result = reader.fetch_pass(_request("https://bank.test/old"), 1)
    finally:
        reader.close()
    page = result["https://bank.test/old"]
    assert isinstance(page, PageFailure)
    assert page.code == SavingsReasonCode.REDIRECT_OUTSIDE.value
    assert _path_calls(calls) == ["/robots.txt", "/old"]


@pytest.mark.parametrize("location", ["https://evil.test/steal", "http://bank.test/new"])
def test_redirect_outside_official_domains_is_blocked_before_request(
    location: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/old":
            return httpx.Response(302, headers={"location": location})
        raise AssertionError(f"outside redirect must not be requested: {request.url}")

    reader, calls, _ = _reader(handler, request_pause_seconds=0.0)
    try:
        result = reader.fetch_pass(_request("https://bank.test/old"), 1)
    finally:
        reader.close()
    page = result["https://bank.test/old"]
    assert isinstance(page, PageFailure)
    assert page.code == SavingsReasonCode.REDIRECT_OUTSIDE.value
    assert _path_calls(calls) == ["/robots.txt", "/old"]


def test_redirect_loop_is_detected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/a":
            return httpx.Response(302, headers={"location": "/b"})
        if request.url.path == "/b":
            return httpx.Response(302, headers={"location": "/a"})
        raise AssertionError("unexpected request")

    reader, calls, _ = _reader(handler, request_pause_seconds=0.0)
    try:
        result = reader.fetch_pass(_request("https://bank.test/a"), 1)
    finally:
        reader.close()
    page = result["https://bank.test/a"]
    assert isinstance(page, PageFailure)
    assert page.code == SavingsReasonCode.REDIRECT_LOOP.value
    assert _path_calls(calls) == ["/robots.txt", "/a", "/b"]


@pytest.mark.parametrize("status", [401, 403, 429])
def test_blocked_http_statuses_do_not_retry_between_passes(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(status, text="blocked")

    reader, calls, _ = _reader(handler)
    try:
        first = reader.fetch_pass(_request(), 1)
        second = reader.fetch_pass(_request(), 2)
    finally:
        reader.close()
    for result in (first, second):
        page = result["https://bank.test/page"]
        assert isinstance(page, PageFailure)
        assert page.code == SavingsReasonCode.BLOCKED.value
    assert _path_calls(calls).count("/page") == 1


def test_challenge_page_is_blocked_without_retry() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return _html("<title>Just a moment...</title>Checking your browser")

    reader, calls, _ = _reader(handler)
    try:
        first = reader.fetch_pass(_request(), 1)
        second = reader.fetch_pass(_request(), 2)
    finally:
        reader.close()
    for result in (first, second):
        page = result["https://bank.test/page"]
        assert isinstance(page, PageFailure)
        assert page.code == SavingsReasonCode.BLOCKED.value
        assert "challenge" in page.detail
    assert _path_calls(calls).count("/page") == 1


def test_challenge_header_blocks_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return _html("contenido normal", **{"cf-mitigated": "challenge"})

    reader, _, _ = _reader(handler)
    try:
        result = reader.fetch_pass(_request(), 1)
    finally:
        reader.close()
    page = result["https://bank.test/page"]
    assert isinstance(page, PageFailure)
    assert page.code == SavingsReasonCode.BLOCKED.value


def test_size_limit_and_unreachable_failures() -> None:
    def big_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return _html("x" * 500)

    reader, _, _ = _reader(big_handler, max_page_bytes=100)
    try:
        result = reader.fetch_pass(_request(), 1)
    finally:
        reader.close()
    page = result["https://bank.test/page"]
    assert isinstance(page, PageFailure)
    assert page.code == SavingsReasonCode.TOO_LARGE.value

    def fail_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        raise httpx.ConnectTimeout("timeout", request=request)

    reader, _, _ = _reader(fail_handler)
    try:
        result = reader.fetch_pass(_request(), 1)
    finally:
        reader.close()
    page = result["https://bank.test/page"]
    assert isinstance(page, PageFailure)
    assert page.code == SavingsReasonCode.UNREACHABLE.value


def test_one_page_downloaded_once_per_pass_for_several_products() -> None:
    institution = SavingsInstitution(
        id="bank_uno",
        name="Banco Uno",
        kind=SavingsInstitutionKind.BANCO,
        official_domains=("bank.test",),
        public_url="https://bank.test/",
    )
    pattern = (
        r"Cuenta Compartida Tasa (?P<rate>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"GAT nominal (?P<gat_nominal>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"GAT real (?P<gat_real>[0-9]{1,2}(?:\.[0-9]{1,2})?)%"
    )
    page_text = "Cuenta Compartida Tasa 7.50% GAT nominal 7.76% GAT real 3.84%"
    pattern_fingerprint = context_fingerprint_for_passage(page_text, pattern)
    assert pattern_fingerprint is not None
    products = tuple(
        SavingsProduct(
            id=product_id,
            institution_id="bank_uno",
            name=f"Producto {product_id}",
            term_days=None,
            conditions="A la vista.",
            min_amount=None,
            max_amount=None,
            rate_kind=SavingsRateKind.FIJA,
            compounding=SavingsCompounding.MONTHLY,
            source_url="https://bank.test/page",
            format=SavingsSourceFormat.HTML,
            pattern=pattern,
            context_fingerprints={"pattern": pattern_fingerprint},
        )
        for product_id in ("uno", "dos")
    )
    document = SavingsRatesDocument(
        schema_version=2, institutions=(institution,), products=products
    )
    assert len(build_page_requests(document)) == 1

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return _html("Cuenta Compartida Tasa 7.50% GAT nominal 7.76% GAT real 3.84%")

    reader, calls, _ = _reader(handler, request_pause_seconds=0.0)
    try:
        run = run_savings_rates(document, reader, SavingsState(), False, date(2026, 12, 27))
    finally:
        reader.close()
    assert _path_calls(calls).count("/page") == 2
    assert _path_calls(calls).count("/robots.txt") == 1
    assert all(evaluation.status.value == "published" for evaluation in run.evaluations.values())


def _minimal_pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(output)
    output += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets[1:]:
        output += f"{offset:010d} 00000 n \n".encode()
    output += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(output)


def test_pdf_text_uses_pdf_library() -> None:
    text = decode_page(_minimal_pdf("Cuenta Demo Tasa 7.50%"), SavingsSourceFormat.PDF)
    assert "Cuenta Demo Tasa 7.50%" in text
    with pytest.raises(ValueError):
        decode_page(b"not a pdf", SavingsSourceFormat.PDF)


def test_saved_pages_reader_and_json_decoding(tmp_path: Path) -> None:
    json_file = tmp_path / "kubo.json"
    json_file.write_text('{ "30 dias": [7.5, 7.76, 3.68] }', encoding="utf-8")
    text = decode_page(json_file.read_bytes(), SavingsSourceFormat.JSON)
    assert '"30 dias": [7.5, 7.76, 3.68]' in text
    with pytest.raises(ValueError):
        decode_page(b"not json", SavingsSourceFormat.JSON)

    page_file = tmp_path / "page.html"
    page_file.write_text(
        "<html><script>x()</script><body>Cuenta Digital Tasa 7.50%</body></html>",
        encoding="utf-8",
    )
    map_path = tmp_path / "map.json"
    map_path.write_text(json.dumps({"https://bank.test/page": "page.html"}), encoding="utf-8")
    reader = SavedPagesReader(map_path)
    page = reader.fetch_pass(_request(), 1)["https://bank.test/page"]
    assert isinstance(page, FetchedPage)
    assert page.text == "Cuenta Digital Tasa 7.50%"
    assert page.final_url == "https://bank.test/page"

    missing = reader.fetch_pass(_request("https://bank.test/absent"), 1)
    failure = missing["https://bank.test/absent"]
    assert isinstance(failure, PageFailure)
    assert failure.code == SavingsReasonCode.UNREACHABLE.value

    bad_map = tmp_path / "bad.json"
    bad_map.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(SavingsRatesError):
        SavedPagesReader(bad_map)
    with pytest.raises(SavingsRatesError):
        SavedPagesReader(tmp_path / "missing-map.json")


def _write_cli_fixture(root: Path) -> tuple[Path, Path, Path, Path]:
    config_dir = root / "config"
    config_dir.mkdir()
    pattern = (
        r"Cuenta Digital a la vista sin plazo Tasa anual "
        r"(?P<rate>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"GAT nominal (?P<gat_nominal>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"GAT real (?P<gat_real>[0-9]{1,2}(?:\.[0-9]{1,2})?)%"
    )
    valid_pattern = (
        r"Vigencia hasta (?P<valid_until>[0-9]{4}-[0-9]{2}-[0-9]{2})"
    )
    page_text = (
        "Cuenta Digital a la vista sin plazo Tasa anual 7.50% "
        "GAT nominal 7.76% GAT real 3.84% Vigencia hasta 2099-01-15."
    )
    pattern_fingerprint = context_fingerprint_for_passage(page_text, pattern)
    valid_fingerprint = context_fingerprint_for_passage(page_text, valid_pattern)
    assert pattern_fingerprint is not None and valid_fingerprint is not None
    savings = {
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
                "name": "Cuenta Digital a la vista",
                "term_days": None,
                "conditions": "A la vista sin plazo.",
                "min_amount": None,
                "max_amount": None,
                "rate_kind": "fija",
                "compounding": "monthly",
                "source_url": "https://bank.test/page",
                "format": "html",
                "pattern": pattern,
                "valid_until_pattern": valid_pattern,
                "context_fingerprints": {
                    "pattern": pattern_fingerprint,
                    "valid_until": valid_fingerprint,
                },
            }
        ],
    }
    (config_dir / "savings_rates.yml").write_text(
        yaml.safe_dump(savings, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    page = root / "page.html"
    page.write_text(
        f"<html><body>{page_text}</body></html>",
        encoding="utf-8",
    )
    map_path = root / "map.json"
    map_path.write_text(json.dumps({"https://bank.test/page": "page.html"}), encoding="utf-8")
    return config_dir, page, map_path, root / "out"


def test_cli_saved_mode_writes_rates_and_state_and_reports_reasons(tmp_path: Path) -> None:
    config_dir, _, map_path, out = _write_cli_fixture(tmp_path)
    rates_path = out / "rates.json"
    state_path = out / "state.json"
    result = runner.invoke(
        cli.app,
        [
            "read-savings-rates",
            "--output",
            str(rates_path),
            "--state",
            str(state_path),
            "--saved-pages",
            str(map_path),
            "--config-dir",
            str(config_dir),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(rates_path.read_text(encoding="utf-8"))
    assert len(payload["tasas"]) == 1
    assert payload["tasas"][0]["tasa_anual_pct"] == "7.50"
    assert payload["tasas"][0]["cita"].startswith("Cuenta Digital")
    assert payload["solo_enlace"] == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["schema_version"] == 3
    assert state["products"]["cuenta_digital"]["last_published"]["rate"] == "7.50"
    assert len(state["products"]["cuenta_digital"]["last_published"]["quotes"]) >= 1
    assert "Reason counts:" in result.output
    assert "published: 1" in result.output
    assert "hidden: 0" in result.output


def test_workflow_is_daily_secret_free_and_pins_actions() -> None:
    root = Path(__file__).resolve().parents[1]
    text = (root / ".github" / "workflows" / "read-savings-rates.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    trigger = workflow.get("on", workflow.get(True))
    assert trigger == {"workflow_dispatch": None, "schedule": [{"cron": "17 14 * * *"}]}
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    assert workflow["concurrency"] == {
        "group": "public-data",
        "cancel-in-progress": False,
    }
    assert "secrets" not in text
    assert "pull_request" not in text
    read_job = workflow["jobs"]["read"]
    assert not {"permissions", "environment", "secrets", "uses"} & set(read_job)
    publish_job = workflow["jobs"]["publish"]
    assert publish_job["needs"] == "read"
    assert publish_job["permissions"] == {"contents": "write"}
    assert "secrets" not in repr(publish_job).lower()
    assert "github.ref == 'refs/heads/main'" in publish_job["if"]
    assert "github.event.repository.fork == false" in publish_job["if"]
    assert "scripts/publish_public_data.sh tasas artifact/tasas.json" in text
    assert "uv run --no-sync mbm export-public-rates --rates rates.json --output tasas.json" in text
    assert "tasas.json" in repr(
        next(
            step["with"]["path"]
            for step in read_job["steps"]
            if step.get("uses", "").startswith("actions/upload-artifact@")
        )
    )
    assert "GH_TOKEN: ${{ github.token }}" in text
    assert "actions/artifacts?name=savings-rates" in text
    assert 'select(.workflow_run.head_branch == "main")' in text
    assert "gh run download" in text
    assert 'gh run download "$last_run" --name savings-rates --dir previous-state' in text
    assert "no previous state artifact in run" not in text
    assert "artifact from run $last_run has no state.json" in text
    assert "retention-days: 90" in text
    assert "previous-state/state.json" in text
    already_known_pin = "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"
    assert already_known_pin in text
    for match in re.finditer(r"uses:\s*([^\s#]+)", text):
        action = match.group(1)
        assert re.search(r"@[0-9a-f]{40}$", action), action
    assert "supabase" not in text.casefold()


@pytest.mark.parametrize("kind", ["corrupt", "missing"])
def test_cli_corrupt_or_missing_previous_state_never_publishes_held_change(
    tmp_path: Path, kind: str
) -> None:
    config_dir, _, map_path, out = _write_cli_fixture(tmp_path)
    previous = tmp_path / "previous.json"
    if kind == "corrupt":
        previous.write_text("{not valid json", encoding="utf-8")
    rates_path = out / "rates.json"
    state_path = out / "state.json"
    result = runner.invoke(
        cli.app,
        [
            "read-savings-rates",
            "--output",
            str(rates_path),
            "--state",
            str(state_path),
            "--previous-state",
            str(previous),
            "--saved-pages",
            str(map_path),
            "--config-dir",
            str(config_dir),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(rates_path.read_text(encoding="utf-8"))
    assert payload["tasas"] == []
    assert payload["solo_enlace"][0]["motivo"] == "previous_state_unreadable"
    assert "warning:" in result.output
    assert state_path.is_file()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    pending = state["products"]["cuenta_digital"]["pending_change"]
    assert pending["rate"] == "7.50"
    assert state["products"]["cuenta_digital"]["withdrawn"] is True


def test_cli_unreadable_previous_state_and_site_down_saves_needs_confirmation(
    tmp_path: Path,
) -> None:
    config_dir, page, map_path, out = _write_cli_fixture(tmp_path)
    page.unlink()
    previous = tmp_path / "previous.json"
    previous.write_text("{not valid json", encoding="utf-8")
    rates_path = out / "rates.json"
    state_path = out / "state.json"
    result = runner.invoke(
        cli.app,
        [
            "read-savings-rates",
            "--output",
            str(rates_path),
            "--state",
            str(state_path),
            "--previous-state",
            str(previous),
            "--saved-pages",
            str(map_path),
            "--config-dir",
            str(config_dir),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(rates_path.read_text(encoding="utf-8"))
    assert payload["tasas"] == []
    assert payload["solo_enlace"][0]["motivo"] == "unreachable"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    product_state = state["products"]["cuenta_digital"]
    assert product_state["needs_confirmation"] is True
    assert product_state["pending_change"] is None


def test_decode_content_extracts_links_and_next_page_data() -> None:
    decoded = decode_content(
        b'<html><body><a href="/files/folleto.pdf">Folleto</a></body></html>',
        SavingsSourceFormat.HTML,
    )
    assert decoded.text == "Folleto"
    assert decoded.links == ("/files/folleto.pdf",)
    next_html = (
        b"<html><body>Visible</body>"
        b'<script id="__NEXT_DATA__" type="application/json">'
        b'{"props":{"faq":"El monto maximo es $3,000,000 MXN"}}</script></html>'
    )
    assert "$3,000,000 MXN" in decode_page(next_html, SavingsSourceFormat.HTML)
    assert (
        decode_page(
            b"<html><script>alert(1)</script><body>Hola</body></html>",
            SavingsSourceFormat.HTML,
        )
        == "Hola"
    )
    assert format_from_url("https://bank.test/a/b.pdf?x=1") is SavingsSourceFormat.PDF
    assert format_from_url("https://bank.test/a/b.json") is SavingsSourceFormat.JSON
    assert format_from_url("https://bank.test/a/b") is SavingsSourceFormat.HTML


def test_discover_link_follows_one_official_document_per_pass(tmp_path: Path) -> None:
    product_page = tmp_path / "producto.html"
    product_page.write_text(
        '<html><body>Producto Demo <a href="/files/folleto.pdf">Folleto</a></body></html>',
        encoding="utf-8",
    )
    leaflet = tmp_path / "folleto.pdf"
    leaflet_text = "Producto Demo Tasa anual 7.50% GAT nominal 7.76% GAT real 3.84%"
    leaflet.write_bytes(_minimal_pdf(leaflet_text))
    map_path = tmp_path / "map.json"
    map_path.write_text(
        json.dumps(
            {
                "https://bank.test/producto": "producto.html",
                "https://bank.test/files/folleto.pdf": "folleto.pdf",
            }
        ),
        encoding="utf-8",
    )
    institution = SavingsInstitution(
        id="bank_uno",
        name="Banco Uno",
        kind=SavingsInstitutionKind.BANCO,
        official_domains=("bank.test",),
        public_url="https://bank.test/",
    )
    discover_pattern = (
        r"Producto Demo Tasa anual (?P<rate>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"GAT nominal (?P<gat_nominal>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"GAT real (?P<gat_real>[0-9]{1,2}(?:\.[0-9]{1,2})?)%"
    )
    discover_fingerprint = context_fingerprint_for_passage(
        leaflet_text, discover_pattern
    )
    assert discover_fingerprint is not None
    product = SavingsProduct(
        id="producto_demo",
        institution_id="bank_uno",
        name="Producto Demo",
        term_days=None,
        conditions="A la vista.",
        min_amount=None,
        max_amount=None,
        rate_kind=SavingsRateKind.FIJA,
        compounding=SavingsCompounding.MONTHLY,
        source_url="https://bank.test/producto",
        format=SavingsSourceFormat.HTML,
        pattern=discover_pattern,
        context_fingerprints={"pattern": discover_fingerprint},
        discover_link={"pattern": r"/files/(?:folleto|folleto-2)\.pdf$"},  # type: ignore[arg-type]
    )
    document = SavingsRatesDocument(
        schema_version=2, institutions=(institution,), products=(product,)
    )
    run = run_savings_rates(
        document,
        SavedPagesReader(map_path),
        SavingsState(),
        False,
        date(2026, 12, 27),
    )
    assert len(run.payload["tasas"]) == 1
    assert run.payload["tasas"][0]["tasa_anual_pct"] == "7.50"
    assert "Producto Demo" in run.payload["tasas"][0]["cita"]

    product_page.write_text("<html><body>Producto Demo sin enlace</body></html>", encoding="utf-8")
    hidden_zero = run_savings_rates(
        document,
        SavedPagesReader(map_path),
        SavingsState(),
        False,
        date(2026, 12, 27),
    )
    assert hidden_zero.payload["tasas"] == []
    assert hidden_zero.payload["solo_enlace"][0]["motivo"] == "quote_found"

    product_page.write_text(
        '<html><body>Producto Demo <a href="/files/folleto.pdf">A</a>'
        '<a href="/files/folleto-2.pdf">B</a></body></html>',
        encoding="utf-8",
    )
    hidden_two = run_savings_rates(
        document,
        SavedPagesReader(map_path),
        SavingsState(),
        False,
        date(2026, 12, 27),
    )
    assert hidden_two.payload["tasas"] == []
    assert hidden_two.payload["solo_enlace"][0]["motivo"] == "quote_found"

    product_page.write_text(
        '<html><body>Producto Demo <a href="/files/folleto.pdf">A</a>'
        '<a href="/files/folleto.pdf">B</a></body></html>',
        encoding="utf-8",
    )
    duplicate = run_savings_rates(
        document,
        SavedPagesReader(map_path),
        SavingsState(),
        False,
        date(2026, 12, 27),
    )
    assert len(duplicate.payload["tasas"]) == 1

    product_page.write_text(
        "<html><body>Producto Demo "
        '<a href="https://evil.test/files/folleto.pdf">A</a></body></html>',
        encoding="utf-8",
    )
    outside = run_savings_rates(
        document,
        SavedPagesReader(map_path),
        SavingsState(),
        False,
        date(2026, 12, 27),
    )
    assert outside.payload["tasas"] == []
    assert outside.payload["solo_enlace"][0]["motivo"] == "quote_found"


def test_run_reads_discovered_pdf_on_declared_asset_domain() -> None:
    leaflet_text = "Producto Demo Tasa anual 7.50% GAT nominal 7.76% GAT real 3.84%"
    pattern = (
        r"Producto Demo Tasa anual (?P<rate>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"GAT nominal (?P<gat_nominal>[0-9]{1,2}(?:\.[0-9]{1,2})?)% "
        r"GAT real (?P<gat_real>[0-9]{1,2}(?:\.[0-9]{1,2})?)%"
    )
    fingerprint = context_fingerprint_for_passage(leaflet_text, pattern)
    assert fingerprint is not None

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.host == "bank.test" and request.url.path == "/producto":
            return _html(
                "<html><body>Producto Demo "
                '<a href="https://assets.bank-cdn.test/files/folleto.pdf">Folleto</a>'
                "</body></html>"
            )
        if (
            request.url.host == "assets.bank-cdn.test"
            and request.url.path == "/files/folleto.pdf"
        ):
            return httpx.Response(
                200,
                content=_minimal_pdf(leaflet_text),
                headers={"content-type": "application/pdf"},
            )
        raise AssertionError(f"unexpected {request.url}")

    institution = SavingsInstitution(
        id="bank_uno",
        name="Banco Uno",
        kind=SavingsInstitutionKind.BANCO,
        official_domains=("bank.test",),
        official_asset_domains=("assets.bank-cdn.test",),
        public_url="https://bank.test/",
    )
    product = SavingsProduct(
        id="producto_demo",
        institution_id="bank_uno",
        name="Producto Demo",
        term_days=None,
        conditions="A la vista.",
        min_amount=None,
        max_amount=None,
        rate_kind=SavingsRateKind.FIJA,
        compounding=SavingsCompounding.MONTHLY,
        source_url="https://bank.test/producto",
        format=SavingsSourceFormat.HTML,
        pattern=pattern,
        context_fingerprints={"pattern": fingerprint},
        discover_link={"pattern": r"/files/folleto\.pdf$"},  # type: ignore[arg-type]
    )
    document = SavingsRatesDocument(
        schema_version=2, institutions=(institution,), products=(product,)
    )
    reader, _, _ = _reader(handler, request_pause_seconds=0.0)
    try:
        run = run_savings_rates(
            document, reader, SavingsState(), False, date(2026, 12, 27)
        )
    finally:
        reader.close()
    assert len(run.payload["tasas"]) == 1
    assert run.payload["tasas"][0]["tasa_anual_pct"] == "7.50"
    assert run.payload["tasas"][0]["url"] == "https://bank.test/producto"

    def undeclared_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.host == "bank.test" and request.url.path == "/producto":
            return _html(
                "<html><body>Producto Demo "
                '<a href="https://cdn.undeclared.test/files/folleto.pdf">Folleto</a>'
                "</body></html>"
            )
        raise AssertionError(f"undeclared document must not be requested: {request.url}")

    reader, calls, _ = _reader(undeclared_handler, request_pause_seconds=0.0)
    try:
        hidden = run_savings_rates(
            document, reader, SavingsState(), False, date(2026, 12, 27)
        )
    finally:
        reader.close()
    assert hidden.payload["tasas"] == []
    assert hidden.payload["solo_enlace"][0]["motivo"] == "quote_found"
    assert all("cdn.undeclared.test" not in call[1] for call in calls)


def test_normal_pages_loading_recaptcha_and_cloudflare_scripts_are_not_blocked() -> None:
    body = (
        "<h1>Cuenta con rendimiento</h1><p>"
        + ("Contenido real de la pagina con tasa y condiciones. " * 40)
        + "</p>"
        '<script src="https://www.google.com/recaptcha/api.js"></script>'
        '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'
        '<div class="cf-chl">captcha</div>'
    )
    contents = (
        f"<html><head><title>Cuenta con rendimiento</title></head>"
        f"<body>{body}</body></html>"
    ).encode()
    assert looks_like_challenge(httpx.Headers(), contents) is False

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, content=contents, headers={"content-type": "text/html"})

    reader, calls, _ = _reader(handler)
    try:
        result = reader.fetch_pass(_request(), 1)
    finally:
        reader.close()
    page = result["https://bank.test/page"]
    assert isinstance(page, FetchedPage)
    assert "Contenido real de la pagina" in page.text
    assert _path_calls(calls) == ["/robots.txt", "/page"]


@pytest.mark.parametrize(
    "title",
    ["Just a moment...", "Attention Required! | Cloudflare", "Access Denied", "Un momento..."],
)
def test_known_challenge_titles_are_blocked(title: str) -> None:
    raw = (
        f"<html><head><title>{title}</title></head><body>full page " + "x" * 2000 + "</body></html>"
    )
    assert looks_like_challenge(httpx.Headers(), raw.encode()) is True


def test_small_visible_page_with_challenge_marker_is_blocked_without_retry() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return _html("Checking your browser captcha required")

    reader, calls, _ = _reader(handler)
    try:
        first = reader.fetch_pass(_request(), 1)
        second = reader.fetch_pass(_request(), 2)
    finally:
        reader.close()
    for result in (first, second):
        page = result["https://bank.test/page"]
        assert isinstance(page, PageFailure)
        assert page.code == SavingsReasonCode.BLOCKED.value
    assert _path_calls(calls).count("/page") == 1


def test_cli_rates_file_matches_site_contract_and_state_keeps_technical_detail(
    tmp_path: Path,
) -> None:
    config_dir, _, map_path, out = _write_cli_fixture(tmp_path)
    rates_path = out / "rates.json"
    state_path = out / "state.json"
    result = runner.invoke(
        cli.app,
        [
            "read-savings-rates",
            "--output",
            str(rates_path),
            "--state",
            str(state_path),
            "--saved-pages",
            str(map_path),
            "--config-dir",
            str(config_dir),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(rates_path.read_text(encoding="utf-8"))
    assert set(payload) == {"generado", "tasas", "solo_enlace"}
    rate = payload["tasas"][0]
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
    assert rate["id"] == "cuenta_digital"
    assert rate["institucion"] == "Banco Uno"
    assert rate["tipo"] == "banco"
    assert rate["producto"] == "Cuenta Digital a la vista"
    assert rate["tasa_anual_pct"] == "7.50"
    assert isinstance(rate["tasa_anual_pct"], str)
    assert rate["tipo_tasa"] == "fija"
    assert rate["plazo_dias"] is None
    assert isinstance(rate["condiciones"], str)
    assert rate["monto_minimo_mxn"] is None
    assert rate["monto_maximo_mxn"] is None
    assert rate["gat_nominal_pct"] == "7.76"
    assert isinstance(rate["gat_nominal_pct"], str)
    assert rate["url"] == "https://bank.test/page"
    assert rate["leida_el"] == payload["generado"]
    assert rate["vence_el"] >= rate["leida_el"]
    assert rate["cita"].startswith("Cuenta Digital")
    assert "gat_real" not in rate
    assert "gat_real_pct" not in rate
    assert "quote" not in rate
    assert "sha256" not in rate
    state = json.loads(state_path.read_text(encoding="utf-8"))
    last = state["products"]["cuenta_digital"]["last_published"]
    assert last["gat_real"] == "3.84"
    assert last["quote"].startswith("Cuenta Digital")
    assert len(last["sha256"]) == 64
    assert state["products"]["cuenta_digital"]["withdrawn"] is False


def test_cli_tampered_previous_state_is_unreadable_and_held_pending(tmp_path: Path) -> None:
    config_dir, _, map_path, out = _write_cli_fixture(tmp_path)
    previous = tmp_path / "previous.json"
    previous.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "products": {
                    "cuenta_digital": {
                        "last_published": {
                            "rate": "99",
                            "gat_nominal": "7.76",
                            "gat_real": "3.84",
                            "quote": "old",
                            "quotes": ["old"],
                            "reading_date": "2026-12-27",
                            "sha256": "a" * 64,
                            "expiry": "2099-01-01",
                            "valid_until": None,
                        },
                        "pending_change": None,
                        "withdrawn": False,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    rates_path = out / "rates.json"
    state_path = out / "state.json"
    result = runner.invoke(
        cli.app,
        [
            "read-savings-rates",
            "--output",
            str(rates_path),
            "--state",
            str(state_path),
            "--previous-state",
            str(previous),
            "--saved-pages",
            str(map_path),
            "--config-dir",
            str(config_dir),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(rates_path.read_text(encoding="utf-8"))
    assert payload["tasas"] == []
    assert payload["solo_enlace"][0]["motivo"] == "previous_state_unreadable"
    assert set(payload["solo_enlace"][0]) == {"institucion", "producto", "url", "motivo"}
    assert payload["solo_enlace"][0]["url"] == "https://bank.test/page"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["products"]["cuenta_digital"]["pending_change"]["rate"] == "7.50"


def test_cli_first_run_without_previous_state_publishes_and_links_have_exact_keys(
    tmp_path: Path,
) -> None:
    config_dir, page, map_path, out = _write_cli_fixture(tmp_path)
    rates_path = out / "rates.json"
    state_path = out / "state.json"
    result = runner.invoke(
        cli.app,
        [
            "read-savings-rates",
            "--output",
            str(rates_path),
            "--state",
            str(state_path),
            "--saved-pages",
            str(map_path),
            "--config-dir",
            str(config_dir),
        ],
    )
    assert result.exit_code == 0, result.output
    assert len(json.loads(rates_path.read_text(encoding="utf-8"))["tasas"]) == 1

    page.write_text("<html><body>Pagina sin tasa.</body></html>", encoding="utf-8")
    hidden_rates = out / "rates-hidden.json"
    hidden_state = out / "state-hidden.json"
    result = runner.invoke(
        cli.app,
        [
            "read-savings-rates",
            "--output",
            str(hidden_rates),
            "--state",
            str(hidden_state),
            "--saved-pages",
            str(map_path),
            "--config-dir",
            str(config_dir),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(hidden_rates.read_text(encoding="utf-8"))
    assert payload["tasas"] == []
    assert set(payload["solo_enlace"][0]) == {"institucion", "producto", "url", "motivo"}
    assert payload["solo_enlace"][0]["url"] == "https://bank.test/page"


def test_cli_savings_rates_context_prints_fingerprints_and_skeleton_only(
    tmp_path: Path,
) -> None:
    config_dir, _, map_path, _ = _write_cli_fixture(tmp_path)
    config_path = config_dir / "savings_rates.yml"
    before = config_path.read_text(encoding="utf-8")
    result = runner.invoke(
        cli.app,
        [
            "savings-rates-context",
            "--saved-pages",
            str(map_path),
            "--config-dir",
            str(config_dir),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "product: cuenta_digital" in result.output
    assert "context_fingerprints:" in result.output
    assert "skeleton:" in result.output
    assert "cuenta digital a la vista sin plazo tasa anual #%" in result.output
    assert config_path.read_text(encoding="utf-8") == before


def test_cli_savings_rates_context_works_before_fingerprints_are_committed(
    tmp_path: Path,
) -> None:
    config_dir, _, map_path, _ = _write_cli_fixture(tmp_path)
    config_path = config_dir / "savings_rates.yml"
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw["products"][0].pop("context_fingerprints")
    config_path.write_text(
        yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    before = config_path.read_text(encoding="utf-8")
    result = runner.invoke(
        cli.app,
        [
            "savings-rates-context",
            "--saved-pages",
            str(map_path),
            "--config-dir",
            str(config_dir),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "product: cuenta_digital" in result.output
    assert "pattern:" in result.output
    assert "MISSING" not in result.output
    assert config_path.read_text(encoding="utf-8") == before
