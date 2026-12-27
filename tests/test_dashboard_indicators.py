"""Unit tests for the dashboard official indicators client and pure helpers."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from mx_bank_monitor.dashboard.indicators import (
    PUBLIC_INDICATOR_COLUMNS,
    DashboardDataError,
    OfficialIndicator,
    available_months,
    display_subject_labels,
    format_mxn_millions,
    format_percent,
    format_udi,
    former_names,
    has_footnote_mark,
    latest_month,
    load_official_indicators,
    month_subject_labels,
    plotly_millions,
    plotly_value,
    rows_for_month,
    sofipo_status_text,
    subject_series,
)

BASE_URL = "https://project.supabase.test"
PUBLISHABLE_KEY = "sb_publishable_indicators_test_key"
SECRET_KEY = "sb_secret_NEVER_LEAK_THIS_SECRET"
SENSITIVE_BODY = "SENSITIVE_BACKEND_BODY_SHOULD_NOT_LEAK"
SAMPLE_SHA = "b" * 64


def _raw_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "indicator_code": "bank_icap",
        "subject_code": "bank_alfa",
        "subject_label": "Banco Alfa",
        "period_end": "2026-06-30",
        "indicator_value": "12.50",
        "unit_code": "percent",
        "verification_status": "verified_two_files",
        "status_reason": None,
        "category": "I",
        "sources": [
            {
                "file_name": "ICAP_BM_202606.pdf",
                "sha256": SAMPLE_SHA,
                "locator": "page 1, line 1",
            }
        ],
        "loaded_at": "2026-06-30T18:30:00+00:00",
    }
    row.update(overrides)
    return row


def _model(**overrides: Any) -> OfficialIndicator:
    return OfficialIndicator.model_validate(_raw_row(**overrides))


def _encode_rows(rows: list[dict[str, Any]]) -> bytes:
    rendered: list[str] = []
    for row in rows:
        placeholder = "__OFFICIAL_VALUE__"
        copy = {**row, "indicator_value": placeholder}
        encoded = json.dumps(copy)
        value = row["indicator_value"]
        if value is None:
            encoded = json.dumps(row)
        else:
            encoded = encoded.replace(f'"{placeholder}"', str(value))
        rendered.append(encoded)
    return ("[" + ",".join(rendered) + "]").encode("utf-8")


def _paged_response(rows: list[dict[str, Any]], request: httpx.Request) -> httpx.Response:
    offset = int(request.url.params["offset"])
    limit = int(request.url.params["limit"])
    chunk = rows[offset : offset + limit]
    if not chunk:
        return httpx.Response(
            416,
            content=b"{}",
            headers={"Content-Range": f"*/{len(rows)}"},
            request=request,
        )
    end = offset + len(chunk) - 1
    status = 206 if end < len(rows) - 1 else 200
    return httpx.Response(
        status,
        content=_encode_rows(chunk),
        headers={"Content-Range": f"{offset}-{end}/{len(rows)}"},
        request=request,
    )


def test_model_is_frozen_exact_and_rules_match_the_table() -> None:
    row = _model()
    assert type(row.indicator_value) is Decimal
    assert row.indicator_value == Decimal("12.50")
    assert row.period_end == date(2026, 6, 30)
    assert row.sources[0].file_name == "ICAP_BM_202606.pdf"
    with pytest.raises(ValidationError):
        row.indicator_code = "bank_ccb"  # type: ignore[misc]

    # Value and status must agree exactly as the table check requires.
    with pytest.raises(ValidationError):
        _model(verification_status="not_available", indicator_value="12.50")
    with pytest.raises(ValidationError):
        _model(verification_status="not_verified", indicator_value="0")
    with pytest.raises(ValidationError):
        _model(verification_status="verified_two_files", indicator_value=None)
    missing = _model(
        indicator_code="sofipo_nicap",
        unit_code="percent",
        verification_status="not_available",
        indicator_value=None,
        status_reason="requirement=0",
    )
    assert missing.indicator_value is None
    not_verified = _model(
        verification_status="not_verified",
        indicator_value=None,
        status_reason="nicap_row_check_failed",
    )
    assert not_verified.indicator_value is None

    # Floats, booleans, non-finite values, bad dates, bad statuses, and extra fields fail.
    for bad in (0.5, True, Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(ValidationError):
            _model(indicator_value=bad)
    with pytest.raises(ValidationError):
        _model(period_end="2026-06-30T00:00:00")
    with pytest.raises(ValidationError):
        _model(period_end=date(2026, 6, 30).isoformat() + "T00:00:00+00:00")
    with pytest.raises(ValidationError):
        _model(verification_status="unknown")
    with pytest.raises(ValidationError):
        _model(unit_code="USD")
    with pytest.raises(ValidationError):
        _model(extra_field="nope")
    with pytest.raises(ValidationError):
        _model(sources=[])
    with pytest.raises(ValidationError):
        _model(loaded_at="2026-06-30T18:30:00")
    with pytest.raises(ValidationError):
        _model(subject_label="")


def test_load_published_indicators_request_contract_and_exact_decimals() -> None:
    seen: list[httpx.Request] = []
    rows = [
        _raw_row(indicator_code="bank_icap", indicator_value="12.345678901234567890"),
        _raw_row(
            indicator_code="bank_ccb",
            subject_code="bank_beta",
            subject_label="Banco Beta",
            indicator_value="13.25",
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            content=_encode_rows(rows),
            headers={"Content-Range": "0-1/2", "Content-Type": "application/json"},
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        loaded = load_official_indicators(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            indicator_codes=("bank_icap", "bank_ccb"),
        )

    assert len(seen) == 1
    request = seen[0]
    assert request.method == "GET"
    assert request.url.path == "/rest/v1/official_indicators_v1"
    assert request.url.params["select"] == ",".join(PUBLIC_INDICATOR_COLUMNS)
    assert request.url.params["order"] == "indicator_code,subject_code,period_end"
    assert request.url.params["indicator_code"] == "in.(bank_icap,bank_ccb)"
    assert request.url.params["limit"] == "1000"
    assert request.url.params["offset"] == "0"
    assert request.headers["apikey"] == PUBLISHABLE_KEY
    assert request.headers["prefer"] == "count=exact"
    assert "authorization" not in request.headers
    assert len(loaded) == 2
    assert type(loaded[0].indicator_value) is Decimal
    assert loaded[0].indicator_value == Decimal("12.345678901234567890")
    assert loaded[1].indicator_value == Decimal("13.25")


def test_load_published_indicators_pages_two_identical_reads() -> None:
    all_rows = [
        _raw_row(
            indicator_code="bank_icap",
            subject_code=f"bank_{index}",
            subject_label=f"Banco {index}",
            period_end=f"2026-0{index + 1}-28",
            indicator_value=f"1{index}.25",
        )
        for index in range(5)
    ]
    offsets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        offsets.append(request.url.params["offset"])
        return _paged_response(all_rows, request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        loaded = load_official_indicators(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            indicator_codes=("bank_icap",),
            page_size=2,
        )

    assert offsets == ["0", "2", "4", "0", "2", "4"]
    assert [row.subject_code for row in loaded] == [f"bank_{index}" for index in range(5)]


def test_load_published_indicators_restarts_with_changed_table() -> None:
    before = [
        _raw_row(
            subject_code=f"bank_{index}",
            subject_label=f"Banco {index}",
            period_end=f"2026-0{index + 1}-28",
            indicator_value="10.00",
        )
        for index in range(4)
    ]
    after = [
        _raw_row(
            subject_code=f"bank_{index}",
            subject_label=f"Banco {index}",
            period_end=f"2026-0{index + 1}-28",
            indicator_value=f"1{index}.50",
        )
        for index in range(4)
    ]
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _paged_response(before if calls <= 2 else after, request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        loaded = load_official_indicators(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            indicator_codes=("bank_icap",),
            page_size=2,
        )

    assert calls == 6
    assert [row.indicator_value for row in loaded] == [
        Decimal("10.50"),
        Decimal("11.50"),
        Decimal("12.50"),
        Decimal("13.50"),
    ]


def test_load_published_indicators_fails_after_repeated_changes() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        total = 3 + calls
        rows = [
            _raw_row(
                subject_code=f"bank_{index}",
                subject_label=f"Banco {index}",
                period_end=f"2026-0{index + 1}-28",
                indicator_value=f"{index}.5",
            )
            for index in range(2)
        ]
        offset = int(request.url.params["offset"])
        return httpx.Response(
            200,
            content=_encode_rows(rows),
            headers={"Content-Range": f"{offset}-{offset + 1}/{total}"},
            request=request,
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(DashboardDataError) as raised,
    ):
        load_official_indicators(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            indicator_codes=("bank_icap",),
            page_size=2,
        )

    assert calls == 6
    assert PUBLISHABLE_KEY not in str(raised.value)


def test_load_published_indicators_404_is_empty_without_extra_requests() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            404,
            content=json.dumps(
                {"code": "PGRST205", "message": "Could not find the table"}
            ).encode(),
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        loaded = load_official_indicators(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            indicator_codes=("bank_icap",),
        )

    assert loaded == ()
    assert calls == 1


def test_load_published_indicators_404_on_page_two_raises_safe_error() -> None:
    calls = 0
    rows = [
        _raw_row(subject_code="bank_a", subject_label="Banco A", indicator_value="12.00"),
        _raw_row(subject_code="bank_b", subject_label="Banco B", indicator_value="13.00"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        offset = int(request.url.params["offset"])
        if offset == 0:
            return httpx.Response(
                206,
                content=_encode_rows(rows[:1]),
                headers={"Content-Range": "0-0/2"},
                request=request,
            )
        return httpx.Response(
            404,
            content=json.dumps(
                {"code": "PGRST205", "message": SENSITIVE_BODY}
            ).encode(),
            request=request,
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(DashboardDataError) as raised,
    ):
        load_official_indicators(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            indicator_codes=("bank_icap",),
            page_size=1,
        )

    assert calls == 2
    message = f"{raised.value!s} {raised.value!r}"
    assert "PGRST205" not in message
    assert SENSITIVE_BODY not in message
    assert PUBLISHABLE_KEY not in message


def test_load_published_indicators_404_with_other_code_raises_safe_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            404,
            content=json.dumps(
                {"code": "PGRST104", "message": SENSITIVE_BODY}
            ).encode(),
            request=request,
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(DashboardDataError) as raised,
    ):
        load_official_indicators(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            indicator_codes=("bank_icap",),
        )

    assert calls == 1
    message = f"{raised.value!s} {raised.value!r}"
    assert SENSITIVE_BODY not in message
    assert SECRET_KEY not in message
    assert PUBLISHABLE_KEY not in message


def test_load_published_indicators_empty_table() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"[]",
            headers={"Content-Range": "*/0"},
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert load_official_indicators(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            indicator_codes=("bank_icap",),
        ) == ()


def test_load_published_indicators_refuses_secret_key_without_network() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("should not contact backend")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(DashboardDataError) as raised,
    ):
        load_official_indicators(
            client,
            BASE_URL,
            SECRET_KEY,
            indicator_codes=("bank_icap",),
        )

    assert SECRET_KEY not in str(raised.value)


@pytest.mark.parametrize(
    "response_factory",
    [
        lambda req: httpx.Response(
            200,
            content=json.dumps(
                [
                    _raw_row(
                        verification_status="not_available",
                        indicator_value="12.50",
                    )
                ]
            ).encode(),
            headers={"Content-Range": "0-0/1"},
            request=req,
        ),
        lambda req: httpx.Response(
            200,
            content=json.dumps([_raw_row(indicator_value=None)]).encode(),
            headers={"Content-Range": "0-0/1"},
            request=req,
        ),
        lambda req: httpx.Response(
            200,
            content=json.dumps([_raw_row(extra=SENSITIVE_BODY)]).encode(),
            headers={"Content-Range": "0-0/1"},
            request=req,
        ),
        lambda req: httpx.Response(
            200,
            content=json.dumps([_raw_row(period_end="not-a-date")]).encode(),
            headers={"Content-Range": "0-0/1"},
            request=req,
        ),
        lambda req: httpx.Response(
            200,
            content=json.dumps([_raw_row(sources=[])]).encode(),
            headers={"Content-Range": "0-0/1"},
            request=req,
        ),
        lambda req: httpx.Response(
            200,
            content=_encode_rows([_raw_row(), _raw_row()]),
            headers={"Content-Range": "0-1/2"},
            request=req,
        ),
        lambda req: httpx.Response(
            200,
            content=f"not-json {SENSITIVE_BODY}".encode(),
            headers={"Content-Range": "*/0"},
            request=req,
        ),
        lambda req: httpx.Response(
            200,
            content=json.dumps({"secret": SENSITIVE_BODY}).encode(),
            headers={"Content-Range": "*/0"},
            request=req,
        ),
        lambda req: httpx.Response(
            302,
            headers={"Location": "https://evil.example/steal"},
            content=SENSITIVE_BODY.encode(),
            request=req,
        ),
        lambda req: httpx.Response(500, content=SENSITIVE_BODY.encode(), request=req),
        lambda req: httpx.Response(
            200,
            content=_encode_rows([_raw_row()]),
            headers={"Content-Range": "0-1/2"},
            request=req,
        ),
    ],
)
def test_load_published_indicators_bad_responses_are_safe(
    response_factory: Any,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return response_factory(request)  # type: ignore[no-any-return]

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(DashboardDataError) as raised,
    ):
        load_official_indicators(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            indicator_codes=("bank_icap",),
        )

    message = f"{raised.value!s} {raised.value!r}"
    assert PUBLISHABLE_KEY not in message
    assert SENSITIVE_BODY not in message
    assert SECRET_KEY not in message


def test_load_published_indicators_validates_inputs() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("should not contact backend")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(DashboardDataError):
            load_official_indicators(
                client,
                BASE_URL,
                PUBLISHABLE_KEY,
                indicator_codes=("bank_icap",),
                page_size=0,
            )
        with pytest.raises(DashboardDataError):
            load_official_indicators(
                client,
                "http://project.supabase.test",
                PUBLISHABLE_KEY,
                indicator_codes=("bank_icap",),
            )
        with pytest.raises(DashboardDataError):
            load_official_indicators(
                client,
                BASE_URL,
                PUBLISHABLE_KEY,
                indicator_codes=(),
            )
        with pytest.raises(DashboardDataError):
            load_official_indicators(
                client,
                BASE_URL,
                PUBLISHABLE_KEY,
                indicator_codes=("bank_icap,bank_ccb",),
            )


def test_display_subject_labels_cleans_footnotes_and_disambiguates() -> None:
    examples = {
        "CAME 3/": "CAME",
        "Impulso 5/": "Impulso",
        "Acción y Evolución *** 3/": "Acción y Evolución",
        "Financiera del Sector Social /10": "Financiera del Sector Social",
        "Auxi ⁶/": "Auxi",
        "Nu México Financiera ¹²/": "Nu México Financiera",
        "SEFIA3/": "SEFIA",
        "Banco S3": "Banco S3",
        "KLAR (Antes SEFIA)": "KLAR (Antes SEFIA)",
    }
    rows = [
        _model(
            subject_code=f"subject_{index}",
            subject_label=label,
            period_end="2026-06-30",
        )
        for index, label in enumerate(examples)
    ]
    labels = display_subject_labels(rows)
    for index, expected in enumerate(examples.values()):
        assert labels[f"subject_{index}"] == expected

    # Newest period wins, and duplicate cleaned labels get their subject code.
    rows = [
        _model(
            subject_code="same_a",
            subject_label="Igual 1/",
            period_end="2026-05-31",
        ),
        _model(
            subject_code="same_b",
            subject_label="Igual",
            period_end="2026-06-30",
        ),
        _model(
            subject_code="changed",
            subject_label="Viejo 2/",
            period_end="2026-05-31",
        ),
        _model(
            subject_code="changed",
            subject_label="Nuevo *** 3/",
            period_end="2026-06-30",
        ),
    ]
    labels = display_subject_labels(rows)
    assert labels["same_a"] == "Igual (same_a)"
    assert labels["same_b"] == "Igual (same_b)"
    assert labels["changed"] == "Nuevo"


def test_month_subject_labels_uses_each_month_name_and_marks_real_renames() -> None:
    rows = [
        _model(
            subject_code="mascaja",
            subject_label="Mascaja 3/",
            period_end="2026-05-31",
        ),
        _model(
            subject_code="mascaja",
            subject_label="Stori",
            period_end="2026-06-30",
        ),
        _model(
            subject_code="alfa",
            subject_label="Banco Alfa 3/",
            period_end="2026-05-31",
        ),
        _model(
            subject_code="alfa",
            subject_label="Banco Alfa México",
            period_end="2026-06-30",
        ),
        _model(
            subject_code="autofin",
            subject_label="Autofin",
            period_end="2026-05-31",
        ),
        _model(
            subject_code="autofin",
            subject_label="Kapital (Antes Autofin)",
            period_end="2026-06-30",
        ),
        _model(
            subject_code="citi",
            subject_label="Deutsche Bank ***",
            period_end="2026-05-31",
        ),
        _model(
            subject_code="citi",
            subject_label="Citi México",
            period_end="2026-06-30",
        ),
    ]

    may = month_subject_labels(rows, date(2026, 5, 31))
    june = month_subject_labels(rows, date(2026, 6, 30))

    assert may["mascaja"] == "Mascaja (hoy Stori)"
    assert may["citi"] == "Deutsche Bank (hoy Citi México)"
    # Containment and the "(antes ...)" part are the same name.
    assert may["alfa"] == "Banco Alfa"
    assert may["autofin"] == "Autofin"
    assert june["mascaja"] == "Stori"
    assert june["autofin"] == "Kapital (Antes Autofin)"
    assert month_subject_labels(rows, date(2026, 7, 31)) == {}


def test_former_names_returns_earlier_different_names_in_time_order() -> None:
    rows = [
        _model(subject_code="old", subject_label="Banco Uno 2/", period_end="2026-01-31"),
        _model(subject_code="old", subject_label="Banco Uno", period_end="2026-02-28"),
        _model(subject_code="old", subject_label="Banco Dos", period_end="2026-03-31"),
        _model(subject_code="old", subject_label="Banco Tres", period_end="2026-04-30"),
        _model(subject_code="old", subject_label="Banco Tres ***", period_end="2026-05-31"),
        _model(subject_code="same", subject_label="Autofin", period_end="2026-01-31"),
        _model(
            subject_code="same",
            subject_label="Kapital (Antes Autofin)",
            period_end="2026-02-28",
        ),
        _model(subject_code="mascaja", subject_label="Mascaja", period_end="2026-01-31"),
        _model(subject_code="mascaja", subject_label="Stori", period_end="2026-02-28"),
    ]

    assert former_names(rows, "old") == ("Banco Uno", "Banco Dos")
    assert former_names(rows, "same") == ()
    assert former_names(rows, "mascaja") == ("Mascaja",)
    assert former_names(rows, "unknown") == ()


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("CAME 3/", True),
        ("Acción y Evolución *** 3/", True),
        ("Financiera del Sector Social /10", True),
        ("Auxi ⁶/", True),
        ("Nu México Financiera ¹²/", True),
        ("SEFIA3/", True),
        ("Banco S3", False),
        ("Gamma *Norte", False),
        ("KLAR (Antes SEFIA)", False),
    ],
)
def test_has_footnote_mark(label: str, expected: bool) -> None:
    assert has_footnote_mark(label) is expected


def _sofipo_model(
    *,
    subject_label: str = "Alfa",
    indicator_value: str | None = "150.00",
    verification_status: str = "verified",
    status_reason: str | None = None,
    category: str | None = "I",
) -> OfficialIndicator:
    return _model(
        indicator_code="sofipo_nicap",
        subject_label=subject_label,
        indicator_value=indicator_value,
        verification_status=verification_status,
        status_reason=status_reason,
        category=category,
    )


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (
            _sofipo_model(
                indicator_value=None,
                verification_status="not_verified",
                status_reason="nicap_row_check_failed",
            ),
            "La CNBV publicó un número, pero no pudimos comprobarlo",
        ),
        (
            _sofipo_model(
                indicator_value=None,
                verification_status="not_available",
                status_reason="net_capital=n.c.;nicap=n.c.",
            ),
            "La CNBV dice que no se puede calcular",
        ),
        (
            _sofipo_model(
                indicator_value=None,
                verification_status="not_available",
                status_reason="net_capital=n.a.;nicap=n.a.",
            ),
            "La CNBV dice que no aplica",
        ),
        (
            _sofipo_model(
                indicator_value=None,
                verification_status="not_available",
                status_reason="net_capital=n.d.;nicap=n.d.",
            ),
            "La CNBV dice que no está disponible",
        ),
        (
            _sofipo_model(
                indicator_value=None,
                verification_status="not_available",
                status_reason="requirement=0",
            ),
            "Sin requerimiento de capital; no se calcula",
        ),
        (
            _sofipo_model(
                indicator_value=None,
                verification_status="not_available",
                status_reason="missing_value",
            ),
            "Sin número en el archivo de la CNBV",
        ),
        (
            _sofipo_model(
                indicator_value=None,
                verification_status="not_available",
                status_reason="net_capital=n.a.;nicap=n.d.",
            ),
            "La CNBV dice que no aplica",
        ),
        (
            _sofipo_model(
                indicator_value=None,
                verification_status="not_available",
                status_reason="requirement=n.d.;requirement=0",
            ),
            "La CNBV dice que no está disponible",
        ),
        (
            _sofipo_model(
                indicator_value=None,
                verification_status="not_verified",
                status_reason="nicap=n.c.",
            ),
            "La CNBV publicó un número, pero no pudimos comprobarlo",
        ),
        (_sofipo_model(indicator_value="131.00"), "En categoría 1"),
        (_sofipo_model(indicator_value="150.00"), "En categoría 1"),
        (_sofipo_model(indicator_value="130.99"), "Abajo de 131%"),
        (_sofipo_model(indicator_value="100.00"), "Abajo de 131%"),
        (_sofipo_model(indicator_value="99.99"), "Abajo de 100%"),
        (
            _sofipo_model(subject_label="Fincomún 3/", indicator_value="104.00"),
            "Abajo de 131%; la CNBV agrega una nota",
        ),
    ],
)
def test_sofipo_status_text_cases_and_order(
    row: OfficialIndicator, expected: str
) -> None:
    assert sofipo_status_text(row) == expected


def test_helpers_months_rows_series_and_formatting() -> None:
    rows = (
        _model(
            subject_code="bank_a",
            subject_label="Banco A",
            period_end="2026-04-30",
            indicator_value="10.00",
        ),
        _model(
            subject_code="bank_a",
            subject_label="Banco A",
            period_end="2026-06-30",
            indicator_value="12.00",
        ),
        _model(
            indicator_code="bank_ccb",
            subject_code="bank_b",
            subject_label="Banco B",
            period_end="2026-07-31",
            indicator_value="13.00",
        ),
    )
    assert available_months(rows) == (
        date(2026, 7, 31),
        date(2026, 6, 30),
        date(2026, 4, 30),
    )
    assert latest_month(rows) == date(2026, 7, 31)
    assert latest_month(()) is None
    assert [row.subject_code for row in rows_for_month(rows, date(2026, 6, 30))] == [
        "bank_a"
    ]

    series = subject_series(rows, "bank_a", indicator_code="bank_icap")
    assert [(point.period_end, point.value) for point in series] == [
        (date(2026, 4, 30), Decimal("10.00")),
        (date(2026, 5, 31), None),
        (date(2026, 6, 30), Decimal("12.00")),
    ]
    all_series = subject_series(rows, "bank_a")
    assert [(point.period_end, point.value) for point in all_series] == [
        (date(2026, 4, 30), Decimal("10.00")),
        (date(2026, 5, 31), None),
        (date(2026, 6, 30), Decimal("12.00")),
        (date(2026, 7, 31), None),
    ]
    assert series[1].indicator is None
    assert series[2].indicator is not None
    assert subject_series(rows, "unknown", indicator_code="bank_icap") == ()
    assert subject_series((), "bank_a") == ()

    assert format_percent(Decimal("12.345")) == "12.35%"
    assert format_percent(Decimal("-1.005")) == "-1.01%"
    assert format_percent(Decimal("1000")) == "1,000.00%"
    assert format_udi(Decimal("8.1234565")) == "8.123457 pesos"
    assert format_udi(Decimal("8.1")) == "8.100000 pesos"
    assert format_mxn_millions(Decimal("1235000")) == "1.24 millones de pesos"
    assert format_mxn_millions(Decimal("-0.001")) == "0.00 millones de pesos"
    assert plotly_value(Decimal("12.50")) == 12.5
    assert plotly_millions(Decimal("1234567.89")) == 1.23456789


def test_former_names_lists_two_names_used_in_the_same_month() -> None:
    rows = [
        _model(subject_code="027032", subject_label=label, period_end=period)
        for label, period in (
            ("Mascaja", "2022-04-30"),
            ("Savvi Financieros", "2022-04-30"),
            ("Stori", "2026-10-31"),
        )
    ]
    assert former_names(rows, "027032") == ("Mascaja", "Savvi Financieros")
