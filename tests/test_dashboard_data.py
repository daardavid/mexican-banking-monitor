"""Unit tests for the dashboard public data client and pure helpers."""

from __future__ import annotations

import ast
import base64
import calendar
import csv
import io
import json
import re
import threading
import time
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from mx_bank_monitor.config.models import (
    Comparability,
    DefinitionLifecycle,
    analytics_definition_hash,
    percentile_definition_hash,
)
from mx_bank_monitor.dashboard.data import (
    ALERTS_NEUTRALITY_NOTE_ES,
    DEFAULT_ANALYTICS_PATH,
    LOW_AMOUNT_TEXT_ES,
    PUBLIC_METRIC_COLUMNS,
    PUBLIC_METRIC_LIGHT_COLUMNS,
    RANKING_ROUNDED_DISPLAY_NOTE_ES,
    RANKING_SCOPE_NOTE_ES,
    DashboardDataError,
    InstitutionSummary,
    MetricInput,
    PublishedMetric,
    SeriesPoint,
    alert_ratio_driver,
    available_months,
    bank_historical_percentile,
    build_month_csv,
    display_accepted_by_label,
    display_comparability_label,
    display_institution_label,
    display_metric_label,
    display_scope_label,
    format_alert_sentence_es,
    format_alerts_coverage_es,
    format_alerts_definitions_es,
    format_alerts_not_evaluated_es,
    format_driver_sentence_es,
    format_exact_amount,
    format_metric_value,
    format_mexico_city_time,
    format_minimum_amount_note_es,
    format_month_es,
    format_no_alerts_es,
    format_percentile_definition_es,
    format_percentile_missing_months_es,
    format_percentile_summary_es,
    format_ranking_coverage_es,
    format_ranking_definition_es,
    format_ranking_excluded_banks_es,
    format_ranking_missing_banks_es,
    format_source_locator,
    growth_nominal_note,
    institution_series,
    institutions_for_metric,
    latest_month,
    load_analytics_config,
    load_published_metric_detail,
    load_published_metric_details,
    load_published_metric_light_inputs,
    load_published_metrics,
    market_share_coverage_sentence,
    metric_codes,
    metric_detail_expectation,
    metric_display_decimal,
    missing_institutions_for_month,
    month_alerts,
    month_bank_ranking,
    percentile_definition_for_metric,
    ranking_definition_for_metric,
    ranking_has_rounded_display_collision,
    require_publishable_key,
    rows_for_metric,
    rows_for_month,
    snapshot_metadata,
    split_low_amounts,
    validate_supabase_url,
    with_light_inputs,
    with_unique_labels,
)
from mx_bank_monitor.domain.alerts import MissingValueFacts
from mx_bank_monitor.domain.metric_engine import round_half_even

BASE_URL = "https://project.supabase.test"
PUBLISHABLE_KEY = "sb_publishable_test_key_marker_12345"
SECRET_KEY = "sb_secret_NEVER_LEAK_THIS_SECRET"
SENSITIVE_BODY = "SENSITIVE_BACKEND_BODY_SHOULD_NOT_LEAK"
SAMPLE_SHA = "a" * 64


def _jwt(payload: dict[str, Any]) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode("ascii").rstrip("=")
    body = (
        base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    )
    return f"{header}.{body}.signature"


def _raw_input(
    *,
    role: str = "numerator",
    concept_code: str = "gross_loans",
    value: str = "2196534521928.73",
    accepted_by: str = "SYSTEM_POLICY",
) -> dict[str, Any]:
    return {
        "role": role,
        "concept_code": concept_code,
        "value": value,
        "unit_code": "MXN",
        "comparability": "EXACT",
        "mapping_version": 1,
        "reported_fact_id": 101 if role == "numerator" else 102,
        "accepted_by": accepted_by,
        "accepted_at": "2026-06-30T15:00:00+00:00",
        "registration_code": "040001",
        "source_concept_code": "40100001",
        "source_code": "cnbv_portfolio",
        "source_url": "https://portafolioinfdoctos.cnbv.gob.mx/example.zip",
        "source_sha256": SAMPLE_SHA,
        "source_first_observed_at": "2026-06-30T14:00:00+00:00",
        "source_locator": {
            "member": "sh_datos_40.csv",
            "line": 12,
            "row": {"sector": "40", "entidad": "040001"},
        },
    }


def _raw_row(
    *,
    metric_code: str = "loans_to_deposits",
    institution_code: str = "bank_alpha",
    institution_label: str = "Banco Alfa",
    period_end: str = "2026-06-30",
    observation_id: int = 1,
    metric_definition_version: int = 1,
    metric_value: str = "0.986299289879092689",
    comparability: str = "EXACT",
    display_format: str = "percent",
    display_decimal_places: int = 2,
    reporting_scope_code: str = "individual_legal_entity",
    reporting_scope_label: str = "Individual legal entity",
) -> dict[str, Any]:
    return {
        "metric_code": metric_code,
        "institution_code": institution_code,
        "period_end": period_end,
        "metric_observation_id": observation_id,
        "metric_definition_version": metric_definition_version,
        "metric_label": "Loans to deposits",
        "methodology_description": "Divide gross loans by traditional deposits.",
        "institution_label": institution_label,
        "reporting_scope_code": reporting_scope_code,
        "reporting_scope_label": reporting_scope_label,
        "metric_value": metric_value,
        "output_unit_code": "ratio",
        "display_format": display_format,
        "display_decimal_places": display_decimal_places,
        "comparability": comparability,
        "inputs": [
            _raw_input(
                role="denominator",
                concept_code="traditional_deposits",
                value="1000000.00",
            ),
            _raw_input(role="numerator", concept_code="gross_loans", value="986299.29"),
        ],
        "calculated_at": "2026-06-30T18:00:00+00:00",
        "published_at": "2026-06-30T18:30:00+00:00",
    }


def _json_array_with_raw_numbers(rows: list[dict[str, Any]]) -> bytes:
    """Emit metric_value as an unquoted JSON number like PostgREST does for numeric columns."""
    rendered_items: list[str] = []
    for row in rows:
        placeholder = "__EXACT_NUMBER__"
        raw_num = str(row["metric_value"])
        copy = {**row, "metric_value": placeholder}
        encoded = json.dumps(copy).replace(f'"{placeholder}"', raw_num)
        rendered_items.append(encoded)
    return ("[" + ",".join(rendered_items) + "]").encode("utf-8")


def _sorted_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        rows,
        key=lambda row: (row["metric_code"], row["institution_code"], row["period_end"]),
    )


def _light_select_indices(select: str) -> list[int]:
    return sorted({int(match) for match in re.findall(r"i(\d+)[rvu]:", select)})


def _filter_values(param: str | None) -> set[str] | None:
    if param is None:
        return None
    if param.startswith("eq."):
        return {param[3:]}
    if param.startswith("in.(") and param.endswith(")"):
        inner = param[4:-1]
        return set(inner.split(",")) if inner else set()
    return None


def _postgrest_metrics_response(
    dataset: list[dict[str, Any]],
    request: httpx.Request,
) -> httpx.Response:
    select = request.url.params.get("select", "")
    limit = int(request.url.params.get("limit", "1000"))
    offset = int(request.url.params.get("offset", "0"))
    if select == "published_at":
        total = len(dataset)
        if total == 0:
            return httpx.Response(
                200,
                content=b"[]",
                headers={"Content-Range": "*/0"},
                request=request,
            )
        newest = max(
            datetime.fromisoformat(row["published_at"]) for row in dataset
        )
        return httpx.Response(
            200,
            content=json.dumps([{"published_at": newest.isoformat()}]).encode(),
            headers={"Content-Range": f"0-0/{total}"},
            request=request,
        )
    if "->>" in select:
        metric_code = request.url.params["metric_code"].removeprefix("eq.")
        scoped = _sorted_rows(
            [row for row in dataset if row["metric_code"] == metric_code]
        )
        total = len(scoped)
        if offset >= total and offset > 0:
            return httpx.Response(
                416,
                content=b"{}",
                headers={"Content-Range": f"*/{total}"},
                request=request,
            )
        chunk = scoped[offset : offset + limit]
        indices = _light_select_indices(select)
        items: list[dict[str, Any]] = []
        for row in chunk:
            item: dict[str, Any] = {
                "metric_code": row["metric_code"],
                "institution_code": row["institution_code"],
                "period_end": row["period_end"],
            }
            raw_inputs = row.get("inputs", [])
            for index in indices:
                if index < len(raw_inputs):
                    raw_input = raw_inputs[index]
                    item[f"i{index}r"] = raw_input.get("role")
                    item[f"i{index}v"] = raw_input.get("value")
                    item[f"i{index}u"] = raw_input.get("unit_code")
                else:
                    item[f"i{index}r"] = None
                    item[f"i{index}v"] = None
                    item[f"i{index}u"] = None
            items.append(item)
        end = offset + len(chunk) - 1
        return httpx.Response(
            206 if end < total - 1 else 200,
            content=json.dumps(items).encode(),
            headers={"Content-Range": f"{offset}-{end}/{total}"},
            request=request,
        )
    metric_filter = _filter_values(request.url.params.get("metric_code"))
    institution_filter = _filter_values(request.url.params.get("institution_code"))
    period_filter = _filter_values(request.url.params.get("period_end"))
    if metric_filter is not None and institution_filter is not None and period_filter is not None:
        matched = [
            row
            for row in _sorted_rows(dataset)
            if row["metric_code"] in metric_filter
            and row["institution_code"] in institution_filter
            and row["period_end"] in period_filter
        ]
        total = len(matched)
        if total == 0:
            return httpx.Response(
                200,
                content=b"[]",
                headers={"Content-Range": "*/0"},
                request=request,
            )
        if offset >= total and offset > 0:
            return httpx.Response(
                416,
                content=b"{}",
                headers={"Content-Range": f"*/{total}"},
                request=request,
            )
        chunk = matched[offset : offset + limit]
        end = offset + len(chunk) - 1
        return httpx.Response(
            206 if end < total - 1 else 200,
            content=_json_array_with_raw_numbers(chunk),
            headers={"Content-Range": f"{offset}-{end}/{total}"},
            request=request,
        )
    scoped = _sorted_rows(dataset)
    total = len(scoped)
    if offset >= total and offset > 0:
        return httpx.Response(
            416,
            content=b"{}",
            headers={"Content-Range": f"*/{total}"},
            request=request,
        )
    chunk = [
        {key: value for key, value in row.items() if key != "inputs"}
        for row in scoped[offset : offset + limit]
    ]
    end = offset + len(chunk) - 1
    return httpx.Response(
        206 if end < total - 1 else 200,
        content=_json_array_with_raw_numbers(chunk),
        headers={"Content-Range": f"{offset}-{end}/{total}"},
        request=request,
    )


def _mock_metrics_handler(
    dataset: list[dict[str, Any]],
) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        return _postgrest_metrics_response(dataset, request)

    return handler


def _load_with_light_inputs(
    dataset: list[dict[str, Any]],
    metric_codes: tuple[str, ...] = ("loans_to_deposits",),
    *,
    page_size: int = 1000,
) -> tuple[PublishedMetric, ...]:
    with httpx.Client(
        transport=httpx.MockTransport(_mock_metrics_handler(dataset))
    ) as client:
        loaded = load_published_metrics(
            client, BASE_URL, PUBLISHABLE_KEY, page_size=page_size
        )
        expected_count, expected_newest = snapshot_metadata(loaded)
        for metric_code in metric_codes:
            light_inputs = load_published_metric_light_inputs(
                client,
                BASE_URL,
                PUBLISHABLE_KEY,
                metric_code=metric_code,
                expected_count=expected_count,
                expected_newest_published_at=expected_newest,
                page_size=page_size,
            )
            loaded = with_light_inputs(loaded, metric_code, light_inputs)
        return loaded


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _model(**kwargs: Any) -> PublishedMetric:
    return PublishedMetric.model_validate(_raw_row(**kwargs))


def test_data_module_never_imports_streamlit() -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "mx_bank_monitor"
        / "dashboard"
        / "data.py"
    )
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name != "streamlit" for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert not node.module.startswith("streamlit")


def test_models_are_frozen_exact_and_reject_floats() -> None:
    row = _model()
    assert type(row.metric_value) is Decimal
    assert row.metric_value == Decimal("0.986299289879092689")
    assert isinstance(row.inputs[0].source_locator, dict)
    assert type(row.inputs[0].value) is Decimal

    with pytest.raises(ValidationError):
        row.metric_code = "other"  # type: ignore[misc]

    with pytest.raises(ValidationError):
        PublishedMetric.model_validate({**_raw_row(), "metric_value": 0.5})

    with pytest.raises(ValidationError):
        PublishedMetric.model_validate({**_raw_row(), "metric_value": True})

    with pytest.raises(ValidationError):
        PublishedMetric.model_validate({**_raw_row(), "metric_value": Decimal("NaN")})

    with pytest.raises(ValidationError):
        MetricInput.model_validate({**_raw_input(), "value": 123.45})

    old_input = MetricInput.model_validate(_raw_input())
    assert old_input.institution_code is None
    assert old_input.period_end is None

    addressed = MetricInput.model_validate(
        {
            **_raw_input(role="denominator"),
            "institution_code": "banca_multiple_total",
            "period_end": "2026-06-30",
        }
    )
    assert addressed.institution_code == "banca_multiple_total"
    assert addressed.period_end == date(2026, 6, 30)

    with pytest.raises(ValidationError):
        MetricInput.model_validate({**_raw_input(), "institution_code": ""})

    with pytest.raises(ValidationError):
        MetricInput.model_validate({**_raw_input(), "period_end": "not-a-date"})


def test_require_publishable_key_rules() -> None:
    assert require_publishable_key(PUBLISHABLE_KEY) == PUBLISHABLE_KEY
    anon_jwt = _jwt({"role": "anon", "iss": "supabase"})
    assert require_publishable_key(anon_jwt) == anon_jwt

    service_jwt = _jwt({"role": "service_role", "iss": "supabase"})
    auth_jwt = _jwt({"role": "authenticated"})
    no_role_jwt = _jwt({"iss": "supabase"})
    invalid_keys = [
        "",
        "   ",
        "sb_publishable_",
        f"{PUBLISHABLE_KEY}\nX-Evil: 1",
        SECRET_KEY,
        service_jwt,
        auth_jwt,
        no_role_jwt,
        "not.a.jwt",
        "only-two.parts",
        "random-api-key",
        "sb_publishable_ñabc",
        "sb_publishable_abc\u201d",
        f"{anon_jwt}ñ",
    ]
    for bad in invalid_keys:
        with pytest.raises(DashboardDataError) as raised:
            require_publishable_key(bad)
        if bad.strip():
            assert bad not in str(raised.value)
            assert bad not in repr(raised.value)


def test_validate_supabase_url_rules() -> None:
    assert validate_supabase_url("https://demo.supabase.co/") == "https://demo.supabase.co"
    assert validate_supabase_url("http://localhost:54321/") == "http://localhost:54321"
    assert validate_supabase_url("http://127.0.0.1:54321") == "http://127.0.0.1:54321"
    assert validate_supabase_url("http://LOCALHOST:8000") == "http://LOCALHOST:8000"

    for bad in [
        "",
        "   ",
        "http://demo.supabase.co",
        "http://localhost.evil.test",
        "http://127.0.0.2:54321",
        "ftp://localhost:54321",
        "https://user:pass@demo.supabase.co",
        "https://demo.supabase.co?a=1",
        "https://demo.supabase.co#frag",
        "https://demo.supabase.co:notaport",
        "https://",
        "https://[::1",
        "https://[abc]",
        "https://ñ.example",
        "https://user:pass@demo\u2100.co",
    ]:
        with pytest.raises(DashboardDataError):
            validate_supabase_url(bad)


def test_load_published_metrics_exact_decimals_and_light_request_contract() -> None:
    seen_requests: list[httpx.Request] = []
    rows_payload = [
        _raw_row(observation_id=1, metric_value="0.986299289879092689"),
        _raw_row(
            institution_code="bank_beta",
            institution_label="Banco Beta",
            observation_id=2,
            metric_value="1",
        ),
    ]
    base_handler = _mock_metrics_handler(rows_payload)

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return base_handler(request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        loaded = load_published_metrics(client, f"{BASE_URL}/", PUBLISHABLE_KEY)

    assert len(seen_requests) == 3
    metadata_requests = [req for req in seen_requests if req.url.params["select"] == "published_at"]
    main_requests = [
        req
        for req in seen_requests
        if req.url.params["select"] == ",".join(PUBLIC_METRIC_LIGHT_COLUMNS)
    ]
    light_requests = [req for req in seen_requests if "->>" in req.url.params["select"]]
    assert len(metadata_requests) == 2
    assert len(main_requests) == 1
    assert len(light_requests) == 0
    main = main_requests[0]
    assert main.method == "GET"
    assert main.url.path == "/rest/v1/regulatory_bank_metrics_v1"
    assert "inputs" not in main.url.params["select"].split(",")
    assert set(main.url.params["select"].split(",")) == set(PUBLIC_METRIC_COLUMNS) - {"inputs"}
    assert main.url.params["order"] == "metric_code,institution_code,period_end"
    assert main.url.params["limit"] == "1000"
    assert main.url.params["offset"] == "0"
    for req in seen_requests:
        assert req.headers["apikey"] == PUBLISHABLE_KEY
        assert "authorization" not in req.headers
    for req in metadata_requests + main_requests:
        assert req.headers["prefer"] == "count=exact"

    assert len(loaded) == 2
    assert type(loaded[0].metric_value) is Decimal
    assert loaded[0].metric_value == Decimal("0.986299289879092689")
    assert type(loaded[0].metric_observation_id) is int
    assert loaded[1].metric_value == Decimal("1")
    assert loaded[0].inputs == ()
    assert loaded[0].input_amounts == ()
    assert loaded[0].light_inputs_loaded is False


def test_load_published_metric_light_inputs_request_contract_and_exact_decimals() -> None:
    raw = _raw_row()
    raw["inputs"][0]["value"] = "250000000.000000000000000001"
    raw["inputs"][1]["value"] = "123456789012345678901234567890.123456789012345678"
    seen: list[httpx.Request] = []
    base_handler = _mock_metrics_handler([raw])

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return base_handler(request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        loaded = load_published_metrics(client, BASE_URL, PUBLISHABLE_KEY)
        expected_count, expected_newest = snapshot_metadata(loaded)
        light = load_published_metric_light_inputs(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            metric_code="loans_to_deposits",
            expected_count=expected_count,
            expected_newest_published_at=expected_newest,
        )
        merged = with_light_inputs(loaded, "loans_to_deposits", light)

    light_requests = [request for request in seen if "->>" in request.url.params.get("select", "")]
    assert len(light_requests) == 1
    request = light_requests[0]
    assert request.url.params["metric_code"] == "eq.loans_to_deposits"
    assert request.headers["prefer"] == "count=exact"
    for expected in (
        "i0r:inputs->0->>role",
        "i0v:inputs->0->>value",
        "i0u:inputs->0->>unit_code",
        "i1r:inputs->1->>role",
        "i1v:inputs->1->>value",
        "i1u:inputs->1->>unit_code",
        "i2r:inputs->2->>role",
        "i2v:inputs->2->>value",
        "i2u:inputs->2->>unit_code",
    ):
        assert expected in request.url.params["select"]
    assert len(merged) == 1
    assert merged[0].inputs == ()
    assert merged[0].light_inputs_loaded is True
    amounts = merged[0].input_amounts
    assert [item.role for item in amounts] == ["denominator", "numerator"]
    assert all(type(item.value) is Decimal for item in amounts)
    assert amounts[0].value == Decimal("250000000.000000000000000001")
    assert format(amounts[0].value, "f") == "250000000.000000000000000001"
    assert amounts[1].value == Decimal(
        "123456789012345678901234567890.123456789012345678"
    )


def test_load_published_metrics_empty_table() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"[]",
            headers={"Content-Range": "*/0"},
            request=request,
        )

    anon_jwt = _jwt({"role": "anon"})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert load_published_metrics(client, "http://127.0.0.1:54321", anon_jwt) == ()


def test_load_published_metrics_pages_until_total_reached() -> None:
    all_rows = [
        _raw_row(
            metric_code="loans_market_share",
            institution_code=f"bank_{idx}",
            institution_label=f"Banco {idx}",
            observation_id=idx + 1,
            metric_value=f"0.{idx + 1}23456789012345678",
        )
        for idx in range(5)
    ]
    main_offsets: list[int] = []
    metadata_requests: list[httpx.Request] = []
    base_handler = _mock_metrics_handler(all_rows)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("select") == "published_at":
            metadata_requests.append(request)
        else:
            main_offsets.append(int(request.url.params["offset"]))
        return base_handler(request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        loaded = load_published_metrics(client, BASE_URL, PUBLISHABLE_KEY, page_size=2)

    assert sorted(main_offsets) == [0, 2, 4]
    assert len(metadata_requests) == 2
    assert [row.institution_code for row in loaded] == [f"bank_{idx}" for idx in range(5)]


def test_load_published_metrics_restarts_when_total_changes_and_recovers() -> None:
    initial_rows = [
        _raw_row(
            metric_code="loans_market_share",
            institution_code=f"bank_{idx}",
            observation_id=idx + 1,
        )
        for idx in range(3)
    ]
    updated_rows = [
        *initial_rows,
        _raw_row(
            metric_code="loans_market_share",
            institution_code="bank_3",
            observation_id=4,
        ),
    ]
    metadata_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal metadata_calls
        if request.url.params.get("select") == "published_at":
            metadata_calls += 1
            # First before-read sees 3; after paging the table has 4.
            dataset = initial_rows if metadata_calls == 1 else updated_rows
            return _postgrest_metrics_response(dataset, request)
        dataset = initial_rows if metadata_calls == 1 else updated_rows
        return _postgrest_metrics_response(dataset, request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        loaded = load_published_metrics(client, BASE_URL, PUBLISHABLE_KEY, page_size=2)

    assert metadata_calls == 4
    assert [row.institution_code for row in loaded] == [
        "bank_0",
        "bank_1",
        "bank_2",
        "bank_3",
    ]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param([0, 1, 2, 3, 4], [1, 2, 3, 4, 9], id="same-total-published-at"),
        pytest.param([0, 1, 2, 3], [0, 1], id="shrinks-below-offset"),
    ],
)
def test_load_published_metrics_never_mixes_two_states(before: list[int], after: list[int]) -> None:
    def rows(numbers: list[int], *, published_at: str) -> list[dict[str, Any]]:
        result = []
        for number in numbers:
            raw = _raw_row(
                metric_code="loans_market_share",
                institution_code=f"bank_{number}",
                observation_id=number + 1,
            )
            raw["published_at"] = published_at
            result.append(raw)
        return result

    before_rows = rows(before, published_at="2026-06-30T18:30:00+00:00")
    after_rows = rows(after, published_at="2026-06-30T19:00:00+00:00")
    metadata_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal metadata_calls
        if request.url.params.get("select") == "published_at":
            metadata_calls += 1
            dataset = before_rows if metadata_calls == 1 else after_rows
            return _postgrest_metrics_response(dataset, request)
        dataset = before_rows if metadata_calls == 1 else after_rows
        return _postgrest_metrics_response(dataset, request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        loaded = load_published_metrics(client, BASE_URL, PUBLISHABLE_KEY, page_size=2)

    assert metadata_calls == 4
    assert [row.institution_code for row in loaded] == [f"bank_{n}" for n in after]


def test_labels_shared_by_two_banks_get_their_code() -> None:
    rows = (
        _model(institution_code="x1", institution_label="Banco X"),
        _model(institution_code="x2", institution_label="Banco X"),
        _model(institution_code="y", institution_label="Banco Y"),
    )
    labels = [row.institution_label for row in with_unique_labels(rows)]
    assert labels == ["Banco X (x1)", "Banco X (x2)", "Banco Y"]


def test_long_values_round_once_and_do_not_fail() -> None:
    row = _model(metric_value="12345678901234567890.123456789012345678", display_decimal_places=12)
    assert format_metric_value(row) == "1,234,567,890,123,456,789,012.345678901235%"


def test_csv_label_cannot_run_as_a_formula() -> None:
    text = build_month_csv((_model(institution_label="=1+1"),))
    assert next(csv.DictReader(io.StringIO(text)))["institution_label"] == "'=1+1"


def test_load_published_metrics_fails_after_three_changed_attempts() -> None:
    dataset = [
        _raw_row(
            metric_code="loans_market_share",
            institution_code=f"bank_{idx}",
            observation_id=idx + 1,
        )
        for idx in range(3)
    ]
    metadata_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal metadata_calls
        if request.url.params.get("select") == "published_at":
            metadata_calls += 1
            dataset_copy = [
                {**row, "published_at": f"2026-06-30T18:{metadata_calls:02d}:00+00:00"}
                for row in dataset
            ]
            return _postgrest_metrics_response(dataset_copy, request)
        return _postgrest_metrics_response(dataset, request)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(DashboardDataError) as raised,
    ):
        load_published_metrics(client, BASE_URL, PUBLISHABLE_KEY, page_size=2)

    assert metadata_calls == 6
    assert "changed repeatedly" in str(raised.value)
    assert PUBLISHABLE_KEY not in str(raised.value)


def _raise_connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"{PUBLISHABLE_KEY} {SENSITIVE_BODY}", request=request)


def _raise_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout(f"{PUBLISHABLE_KEY} {SENSITIVE_BODY}", request=request)


@pytest.mark.parametrize(
    ("case", "response_factory"),
    [
        ("network_error", _raise_connect_error),
        ("timeout", _raise_timeout),
        (
            "redirect",
            lambda req: httpx.Response(
                302,
                headers={"Location": "https://evil.example/steal"},
                content=SENSITIVE_BODY.encode(),
                request=req,
            ),
        ),
        (
            "http_500",
            lambda req: httpx.Response(500, content=SENSITIVE_BODY.encode(), request=req),
        ),
        (
            "http_401",
            lambda req: httpx.Response(401, content=SENSITIVE_BODY.encode(), request=req),
        ),
        (
            "missing_content_range",
            lambda req: httpx.Response(200, content=b"[]", request=req),
        ),
        (
            "unbounded_content_range",
            lambda req: httpx.Response(
                200, content=b"[]", headers={"Content-Range": "*/*"}, request=req
            ),
        ),
        (
            "inverted_content_range",
            lambda req: httpx.Response(
                200, content=b"[]", headers={"Content-Range": "2-1/5"}, request=req
            ),
        ),
        (
            "star_nonzero_content_range",
            lambda req: httpx.Response(
                200, content=b"[]", headers={"Content-Range": "*/3"}, request=req
            ),
        ),
        (
            "row_count_mismatch",
            lambda req: httpx.Response(
                200,
                content=_json_array_with_raw_numbers([_raw_row()]),
                headers={"Content-Range": "0-1/2"},
                request=req,
            ),
        ),
        (
            "invalid_json",
            lambda req: httpx.Response(
                200,
                content=f"not-json {SENSITIVE_BODY}".encode(),
                headers={"Content-Range": "*/0"},
                request=req,
            ),
        ),
        (
            "nan_json",
            lambda req: httpx.Response(
                200,
                content=_json_array_with_raw_numbers([_raw_row(metric_value="NaN")]),
                headers={"Content-Range": "0-0/1"},
                request=req,
            ),
        ),
        (
            "non_array_json",
            lambda req: httpx.Response(
                200,
                content=json.dumps({"secret": SENSITIVE_BODY}).encode(),
                headers={"Content-Range": "0-0/1"},
                request=req,
            ),
        ),
        (
            "validation_error",
            lambda req: httpx.Response(
                200,
                content=json.dumps(
                    [{**_raw_row(), "comparability": SENSITIVE_BODY}]
                ).encode(),
                headers={"Content-Range": "0-0/1"},
                request=req,
            ),
        ),
    ],
)
def test_load_published_metrics_failures_are_safe(
    case: str,
    response_factory: Any,
) -> None:
    request_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        return response_factory(request)  # type: ignore[no-any-return]

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(DashboardDataError) as raised,
    ):
        load_published_metrics(client, BASE_URL, PUBLISHABLE_KEY)

    message = f"{raised.value!s} {raised.value!r}"
    assert PUBLISHABLE_KEY not in message, case
    assert SENSITIVE_BODY not in message, case
    if case == "redirect":
        assert request_count == 1


def test_load_published_metrics_rejects_bad_page_size() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("should not contact backend")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(DashboardDataError),
    ):
        load_published_metrics(client, BASE_URL, PUBLISHABLE_KEY, page_size=0)


def test_pure_query_helpers() -> None:
    rows = (
        _model(
            institution_code="bank_a",
            institution_label="Banco Alfa",
            period_end="2026-04-30",
            observation_id=1,
            metric_value="0.80",
        ),
        _model(
            institution_code="bank_a",
            institution_label="Banco Alfa",
            period_end="2026-06-30",
            observation_id=2,
            metric_value="0.95",
        ),
        _model(
            institution_code="bank_b",
            institution_label="Banco Beta",
            period_end="2026-05-31",
            observation_id=3,
            metric_value="0.70",
        ),
        _model(
            institution_code="bank_c",
            institution_label="Banco Gamma",
            period_end="2026-06-30",
            observation_id=4,
            metric_value="0.99",
        ),
        _model(
            metric_code="other_metric",
            institution_code="bank_other",
            institution_label="Banco Otro",
            period_end="2026-07-31",
            observation_id=5,
            metric_value="0.50",
        ),
    )

    assert metric_codes(rows) == ("loans_to_deposits", "other_metric")
    ltd_rows = rows_for_metric(rows, "loans_to_deposits")
    assert latest_month(ltd_rows) == date(2026, 6, 30)
    assert latest_month(()) is None
    assert available_months(ltd_rows) == (
        date(2026, 6, 30),
        date(2026, 5, 31),
        date(2026, 4, 30),
    )
    assert [row.institution_code for row in rows_for_month(ltd_rows, date(2026, 6, 30))] == [
        "bank_c",
        "bank_a",
    ]
    assert institutions_for_metric(ltd_rows) == (
        InstitutionSummary("bank_a", "Banco Alfa"),
        InstitutionSummary("bank_b", "Banco Beta"),
        InstitutionSummary("bank_c", "Banco Gamma"),
    )
    assert missing_institutions_for_month(ltd_rows, date(2026, 6, 30)) == (
        InstitutionSummary("bank_b", "Banco Beta"),
    )

    series_a = institution_series(ltd_rows, "bank_a")
    assert [(p.period_end, p.value) for p in series_a] == [
        (date(2026, 4, 30), Decimal("0.80")),
        (date(2026, 5, 31), None),
        (date(2026, 6, 30), Decimal("0.95")),
    ]
    assert series_a[1] == SeriesPoint(date(2026, 5, 31), None, None)

    series_b = institution_series(ltd_rows, "bank_b")
    assert [(p.period_end, p.value) for p in series_b] == [
        (date(2026, 5, 31), Decimal("0.70")),
        (date(2026, 6, 30), None),
    ]

    series_c = institution_series(ltd_rows, "bank_c")
    assert [(p.period_end, p.value) for p in series_c] == [
        (date(2026, 6, 30), Decimal("0.99")),
    ]
    assert institution_series(ltd_rows, "unknown") == ()
    assert institution_series((), "bank_a") == ()


def test_formatting_and_csv_helpers() -> None:
    assert format_month_es(date(2026, 6, 30)) == "junio 2026"
    assert format_month_es(date(2025, 12, 31)) == "diciembre 2025"

    assert display_metric_label("loans_to_deposits", "Fallback") == "Créditos / depósitos"
    assert (
        display_metric_label("loans_market_share", "Fallback")
        == "Participación en cartera de crédito"
    )
    assert (
        display_metric_label("deposits_market_share", "Fallback")
        == "Participación en captación tradicional"
    )
    assert (
        display_metric_label("loans_yoy_growth", "Fallback") == "Crecimiento anual de cartera"
    )
    assert (
        display_metric_label("deposits_yoy_growth", "Fallback")
        == "Crecimiento anual de captación"
    )
    assert display_metric_label("delinquency_ratio", "Fallback") == "Índice de morosidad (IMOR)"
    assert display_metric_label("unknown_code", "Fallback") == "Fallback"
    assert display_institution_label("banca_multiple_total") == "Total Banca Múltiple"
    assert display_institution_label("other_code") == "other_code"
    assert display_scope_label("individual_legal_entity", "Fallback") == "Banco individual"
    assert display_scope_label("other_scope", "Otro alcance") == "Otro alcance"
    assert display_comparability_label("EXACT") == "Exacta"
    assert display_comparability_label("HARMONIZED") == "Armonizada"
    assert display_comparability_label("PROXY") == "Aproximada"
    assert display_accepted_by_label("HUMAN") == "Persona"
    assert display_accepted_by_label("SYSTEM_POLICY") == "Regla automática"

    assert metric_display_decimal(Decimal("0.12345"), "percent", 2) == Decimal("12.34")
    assert metric_display_decimal(Decimal("0.12355"), "percent", 2) == Decimal("12.36")
    assert format_metric_value(_model(metric_value="0.986299289879092689")) == "98.63%"
    assert (
        format_metric_value(
            _model(metric_value="12.345", display_format="number", display_decimal_places=1)
        )
        == "12.3"
    )
    assert format_exact_amount(Decimal("2196534521928.73"), "MXN") == "2,196,534,521,928.73 MXN"

    utc_dt = datetime(2026, 6, 30, 18, 30, 0, tzinfo=UTC)
    assert format_mexico_city_time(utc_dt) == "2026-06-30 12:30:00 (Ciudad de México)"

    locator_text = format_source_locator({"member": "sh.csv", "row": {"b": "2", "a": "1"}})
    assert locator_text == "member: sh.csv; row: {a=1, b=2}"

    exact_row = _model(metric_value="0.986299289879092689")
    csv_text = build_month_csv((exact_row,))
    parsed = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(parsed) == 1
    assert parsed[0]["metric_value"] == "0.986299289879092689"
    assert parsed[0]["display_value"] == "98.63%"


def test_market_share_coverage_sentence_uses_exact_decimals_and_checks_missing_banks() -> None:
    rows = (
        _model(
            metric_code="loans_market_share",
            institution_code="bank_a",
            institution_label="Banco Alfa",
            observation_id=1,
            metric_value="0.10004",
        ),
        _model(
            metric_code="loans_market_share",
            institution_code="bank_b",
            institution_label="Banco Beta",
            observation_id=2,
            metric_value="0.10004",
        ),
    )
    # Rounded sum 10.00% + 10.00% = 20.00%; exact Decimal sum 0.20008 rounds to 20.01%.
    assert market_share_coverage_sentence("loans_market_share", rows, ()) == (
        "Los bancos cubiertos concentran en conjunto el 20.01% del sistema en este mes."
    )
    assert market_share_coverage_sentence("deposits_market_share", rows, ()) == (
        "Los bancos cubiertos concentran en conjunto el 20.01% del sistema en este mes."
    )
    missing_text = market_share_coverage_sentence(
        "loans_market_share",
        rows,
        (InstitutionSummary("bank_c", "Banco Gamma"),),
    )
    assert missing_text is not None
    assert "falta" in missing_text.lower()
    assert "%" not in missing_text
    proxy_rows = (rows[0], rows[1].model_copy(update={"comparability": "PROXY"}))
    proxy_text = market_share_coverage_sentence("loans_market_share", proxy_rows, ())
    assert proxy_text is not None
    assert "aproximado" in proxy_text
    assert "%" not in proxy_text
    assert market_share_coverage_sentence("loans_to_deposits", rows, ()) is None

    # A covered bank that never had this metric is missing too, not silently left out.
    other = _model(
        metric_code="loans_to_deposits",
        institution_code="bank_c",
        institution_label="Banco Gamma",
        observation_id=3,
    )
    assert missing_institutions_for_month(
        (*rows, other), rows[0].period_end, metric_code="loans_market_share"
    ) == (InstitutionSummary("bank_c", "Banco Gamma"),)

def test_growth_labels_nominal_note_and_negative_formatting() -> None:
    for code in ("loans_yoy_growth", "deposits_yoy_growth"):
        note = growth_nominal_note(code)
        assert note is not None
        assert "nominal" in note.lower()
        assert "inflación" in note.lower()
    assert growth_nominal_note("loans_to_deposits") is None
    assert growth_nominal_note("loans_market_share") is None

    assert metric_display_decimal(Decimal("-0.05234"), "percent", 2) == Decimal("-5.23")
    assert metric_display_decimal(Decimal("-0.00001"), "percent", 2) == Decimal("0.00")

    neg_row = _model(
        metric_code="loans_yoy_growth",
        institution_code="bank_neg",
        institution_label="Banco Negativo",
        observation_id=10,
        metric_value="-0.052300000000000000",
    )
    pos_row = _model(
        metric_code="loans_yoy_growth",
        institution_code="bank_pos",
        institution_label="Banco Positivo",
        observation_id=11,
        metric_value="0.081000000000000000",
    )
    assert format_metric_value(neg_row) == "-5.23%"
    ordered_codes = [
        row.institution_code for row in rows_for_month((neg_row, pos_row), date(2026, 6, 30))
    ]
    assert ordered_codes == ["bank_pos", "bank_neg"]
    parsed = list(csv.DictReader(io.StringIO(build_month_csv((pos_row, neg_row)))))
    assert parsed[1]["metric_value"] == "-0.052300000000000000"
    assert parsed[1]["display_value"] == "-5.23%"


def test_analytics_config_loading_and_percentile_texts(tmp_path: Path) -> None:
    loaded = load_analytics_config(DEFAULT_ANALYTICS_PATH)
    assert loaded.error_message is None
    assert loaded.document is not None
    definition = percentile_definition_for_metric(loaded.document, "loans_yoy_growth")
    assert definition is not None
    assert percentile_definition_for_metric(loaded.document, "unknown_metric") is None

    missing = load_analytics_config(tmp_path / "missing.yml")
    assert missing.document is None
    assert missing.error_message is not None
    assert "alertas del mes" in missing.error_message
    assert "ranking comparable" in missing.error_message
    assert "percentil histórico" in missing.error_message

    broken_path = tmp_path / "analytics.yml"
    broken_path.write_text("percentiles: [\n", encoding="utf-8")
    broken = load_analytics_config(broken_path)
    assert broken.document is None
    assert broken.error_message is not None
    assert "alertas del mes" in broken.error_message
    assert "ranking comparable" in broken.error_message
    assert "percentil histórico" in broken.error_message

    # 14 months with one gap (Aug 2025): 13 observations ending Jun 2026.
    months = [
        "2025-05-31",
        "2025-06-30",
        "2025-07-31",
        "2025-09-30",
        "2025-10-31",
        "2025-11-30",
        "2025-12-31",
        "2026-01-31",
        "2026-02-28",
        "2026-03-31",
        "2026-04-30",
        "2026-05-31",
        "2026-06-30",
    ]
    rows = tuple(
        _model(
            metric_code="loans_yoy_growth",
            institution_code="bank_a",
            period_end=month,
            observation_id=index + 1,
            metric_value=f"0.{index + 1:02d}",
        )
        for index, month in enumerate(months)
    )
    computed = bank_historical_percentile(rows, "bank_a", date(2026, 6, 30), definition)
    summary = format_percentile_summary_es(computed, definition)
    assert "Percentil histórico: 96.2 (13 de 36 meses;" in summary
    assert "su propia historia, no con otros bancos" in summary
    assert format_percentile_missing_months_es(computed) == (
        "Meses sin dato dentro de la ventana histórica: agosto 2025."
    )

    detail = format_percentile_definition_es(definition, computed)
    assert "historical_percentile v1" in detail
    assert percentile_definition_hash(definition)[:12] in detail
    assert "agosto 2025" in detail
    assert "su propia historia, no con otros bancos" in detail

    missing_res = bank_historical_percentile(rows[:-1], "bank_a", date(2026, 6, 30), definition)
    assert "no hay dato publicado" in format_percentile_summary_es(missing_res, definition)

    proxy_rows = (*rows[:-1], rows[-1].model_copy(update={"comparability": "PROXY"}))
    proxy_res = bank_historical_percentile(proxy_rows, "bank_a", date(2026, 6, 30), definition)
    assert "no es comparable" in format_percentile_summary_es(proxy_res, definition)

    short_res = bank_historical_percentile(rows[1:], "bank_a", date(2026, 6, 30), definition)
    assert "al menos 13 meses" in format_percentile_summary_es(short_res, definition)
    assert "disponibles: 12" in format_percentile_summary_es(short_res, definition)


def test_month_bank_ranking_and_spanish_texts() -> None:
    loaded = load_analytics_config(DEFAULT_ANALYTICS_PATH)
    assert loaded.document is not None
    definition = ranking_definition_for_metric(loaded.document, "loans_to_deposits")
    assert definition is not None
    assert ranking_definition_for_metric(loaded.document, "unknown_metric") is None

    full_rows = (
        _model(
            institution_code="bank_a",
            institution_label="Banco Alfa",
            observation_id=1,
            metric_value="0.95",
        ),
        _model(
            institution_code="bank_b",
            institution_label="Banco Beta",
            observation_id=2,
            metric_value="0.80",
        ),
        _model(
            institution_code="bank_c",
            institution_label="Banco Gamma",
            observation_id=3,
            metric_value="0.80",
        ),
        _model(
            institution_code="bank_d",
            institution_label="Banco Delta",
            observation_id=4,
            metric_value="0.70",
        ),
    )
    full_result = month_bank_ranking(full_rows, date(2026, 6, 30), definition)
    assert [(entry.position, entry.institution_code) for entry in full_result.entries] == [
        (1, "bank_a"),
        (2, "bank_b"),
        (2, "bank_c"),
        (4, "bank_d"),
    ]
    assert format_ranking_coverage_es(full_result, definition) == (
        "Cobertura del ranking: 4 de 4 bancos cubiertos con dato comparable."
    )
    rows_by_code = {row.institution_code: row for row in full_rows}
    labels_by_code = {row.institution_code: row.institution_label for row in full_rows}
    assert not ranking_has_rounded_display_collision(full_result, rows_by_code)
    assert format_ranking_excluded_banks_es(full_result, rows_by_code) is None
    assert format_ranking_missing_banks_es(full_result, labels_by_code) is None

    detail = format_ranking_definition_es(
        definition, full_result, scope_label="Individual legal entity"
    )
    assert "comparable_bank_ranking v1" in detail
    assert analytics_definition_hash(definition)[:12] in detail
    assert "Banco individual" in detail
    assert "1, 2, 3, 4" in detail
    assert "solo a los bancos incluidos en el monitor y no al sistema completo" in (
        RANKING_SCOPE_NOTE_ES
    )
    assert "un valor mayor y no que un banco sea mejor" in RANKING_SCOPE_NOTE_ES

    # Values differing only after 2 displayed decimal places keep distinct positions.
    near_rows = (
        _model(
            institution_code="bank_a",
            institution_label="Banco Alfa",
            observation_id=10,
            metric_value="0.100040000000000000",
        ),
        _model(
            institution_code="bank_b",
            institution_label="Banco Beta",
            observation_id=11,
            metric_value="0.100030000000000000",
        ),
        _model(
            institution_code="bank_proxy",
            institution_label="Banco Proxy",
            observation_id=12,
            metric_value="0.500000000000000000",
            comparability="PROXY",
        ),
        _model(
            institution_code="bank_missing",
            institution_label="Banco Ausente",
            period_end="2026-05-31",
            observation_id=13,
            metric_value="0.200000000000000000",
        ),
    )
    near_result = month_bank_ranking(near_rows, date(2026, 6, 30), definition)
    assert [(entry.position, entry.institution_code) for entry in near_result.entries] == [
        (1, "bank_a"),
        (2, "bank_b"),
    ]
    near_by_code = {
        row.institution_code: row for row in near_rows if row.period_end == date(2026, 6, 30)
    }
    near_labels = {row.institution_code: row.institution_label for row in near_rows}
    assert ranking_has_rounded_display_collision(near_result, near_by_code)
    assert "no son empate" in RANKING_ROUNDED_DISPLAY_NOTE_ES
    assert format_ranking_coverage_es(near_result, definition) == (
        "Cobertura del ranking: 2 de 4 bancos cubiertos con dato comparable."
    )
    assert format_ranking_excluded_banks_es(near_result, near_by_code) == (
        "Bancos excluidos del ranking por comparabilidad no permitida: Banco Proxy (aproximada)."
    )
    assert format_ranking_missing_banks_es(near_result, near_labels) == (
        "Bancos cubiertos excluidos del ranking por falta de dato publicado en este mes: "
        "Banco Ausente."
    )

    mixed_scope_rows = (
        _model(institution_code="bank_a", observation_id=20, metric_value="0.90"),
        _model(
            institution_code="bank_b",
            observation_id=21,
            metric_value="0.80",
            reporting_scope_code="bank_with_sofom_er",
        ),
    )
    mixed_scope = month_bank_ranking(mixed_scope_rows, date(2026, 6, 30), definition)
    assert mixed_scope.reason == "mixed_scope"
    assert "alcances de reporte distintos" in format_ranking_coverage_es(mixed_scope, definition)

    mixed_version_rows = (
        _model(
            institution_code="bank_a",
            observation_id=30,
            metric_value="0.90",
            metric_definition_version=1,
        ),
        _model(
            institution_code="bank_b",
            observation_id=31,
            metric_value="0.80",
            metric_definition_version=2,
        ),
    )
    mixed_version = month_bank_ranking(mixed_version_rows, date(2026, 6, 30), definition)
    assert mixed_version.reason == "mixed_definition_version"
    assert "versiones distintas de definición" in format_ranking_coverage_es(
        mixed_version, definition
    )

    other_metric = _model(
        metric_code="loans_yoy_growth", institution_code="bank_z", observation_id=40
    )
    with_gap = month_bank_ranking(
        (*mixed_version_rows[:1], other_metric),
        date(2026, 6, 30),
        definition,
        metric_code=mixed_version_rows[0].metric_code,
    )
    assert with_gap.missing_value_banks == ("bank_z",)
    assert with_gap.banks_covered == 2

    one_bank = month_bank_ranking(full_rows[:1], date(2026, 6, 30), definition)
    assert one_bank.reason == "not_enough_banks"
    assert "al menos 2 bancos comparables (1 de 1 bancos cubiertos con dato comparable)" in (
        format_ranking_coverage_es(one_bank, definition)
    )


def test_month_alerts_drivers_and_spanish_texts() -> None:
    loaded = load_analytics_config(DEFAULT_ANALYTICS_PATH)
    assert loaded.document is not None
    document = loaded.document

    # 14 months of loans_market_share for BBVA México: May 2025..Jun 2026.
    # May->Jun jumps from 1000/10000 = 0.10 to 1383/12500 = 0.11064 (+1.06 pp).
    # Parts: +3.45 pp (bank loans) and -2.38 pp (system total); 3.45 - 2.38 = 1.07 != 1.06.
    months = [
        "2025-05-31",
        "2025-06-30",
        "2025-07-31",
        "2025-08-31",
        "2025-09-30",
        "2025-10-31",
        "2025-11-30",
        "2025-12-31",
        "2026-01-31",
        "2026-02-28",
        "2026-03-31",
        "2026-04-30",
        "2026-05-31",
        "2026-06-30",
    ]
    rows: list[PublishedMetric] = []
    for idx, month in enumerate(months):
        is_last = idx == len(months) - 1
        num_val = "1383" if is_last else str(988 + idx)
        den_val = "12500" if is_last else "10000"
        metric_val = "0.110640000000000000" if is_last else f"0.0{988 + idx}"
        if idx == len(months) - 2:
            num_val = "1000"
            metric_val = "0.100000000000000000"
        raw = _raw_row(
            metric_code="loans_market_share",
            institution_code="bbva_mexico",
            institution_label="BBVA México",
            period_end=month,
            observation_id=idx + 1,
            metric_value=metric_val,
        )
        raw["inputs"] = [
            {
                **_raw_input(role="numerator", concept_code="gross_loans", value=num_val),
                "institution_code": "bbva_mexico",
                "period_end": month,
            },
            {
                **_raw_input(role="denominator", concept_code="gross_loans", value=den_val),
                "institution_code": "banca_multiple_total",
                "period_end": month,
            },
        ]
        rows.append(PublishedMetric.model_validate(raw))

    # Second covered bank has May in loans_market_share and is missing June -> missing_value.
    rows.append(
        _model(
            metric_code="loans_market_share",
            institution_code="banorte",
            institution_label="Banorte",
            period_end="2026-05-31",
            observation_id=50,
            metric_value="0.120000000000000000",
        )
    )

    result = month_alerts(rows, date(2026, 6, 30), document)
    assert [(a.alert_code, a.metric_code, a.institution_code) for a in result.alerts] == [
        ("largest_monthly_change", "loans_market_share", "bbva_mexico"),
        ("missing_value", "loans_market_share", "banorte"),
    ]

    change_alert, missing_alert = result.alerts
    change_sentence = format_alert_sentence_es(
        change_alert,
        bank_label="BBVA México",
        metric_fallback_label="Loan market share",
    )
    assert change_sentence == (
        "BBVA México: la participación en cartera subió 1.06 puntos porcentuales, "
        "su mayor cambio mensual entre 13 comparables (ventana de 36 meses)."
    )

    driver = alert_ratio_driver(rows, change_alert, document)
    assert driver is not None
    assert driver.reason is None
    driver_sentence = format_driver_sentence_es(
        driver, metric_institution_code="bbva_mexico"
    )
    assert driver_sentence == (
        "En el mes el indicador subió 1.06 puntos porcentuales: la cartera del banco subió "
        "(efecto +3.45) y el total del sistema subió (efecto -2.38). "
        "Cifras redondeadas por separado."
    )

    missing_sentence = format_alert_sentence_es(
        missing_alert,
        bank_label="Banorte",
        metric_fallback_label="Loan market share",
    )
    assert missing_sentence == (
        "Banorte: no tiene dato publicado de la participación en cartera en junio 2026, "
        "después de haber tenido dato en mayo 2026."
    )
    assert alert_ratio_driver(rows, missing_alert, document) is None

    coverage_line = format_alerts_coverage_es(result)
    assert "3 revisiones evaluadas" in coverage_line
    assert "no evaluadas" in coverage_line

    reasons_md = format_alerts_not_evaluated_es(
        result,
        bank_labels={"bbva_mexico": "BBVA México", "banorte": "Banorte"},
        metric_fallbacks={"loans_market_share": "Loan market share"},
    )
    assert "Resumen por motivo" in reasons_md
    assert "Sin dato publicado en este mes" in reasons_md

    definitions_md = format_alerts_definitions_es(document)
    for alert_def in document.alerts:
        assert f"{alert_def.code} v{alert_def.definition_version}" in definitions_md
        assert analytics_definition_hash(alert_def)[:12] in definitions_md
    for driver_def in document.drivers:
        assert f"{driver_def.code} v{driver_def.definition_version}" in definitions_md
        assert analytics_definition_hash(driver_def)[:12] in definitions_md

    # No-alert month text with evaluated count.
    calm_result = month_alerts(rows[:2], date(2025, 6, 30), document)
    assert calm_result.alerts == ()
    assert format_no_alerts_es(calm_result) == "Sin alertas este mes (1 revisión evaluada)."

    # Neutrality check: no value-judgment or recommendation wording.
    all_texts = "\n".join(
        [
            change_sentence,
            driver_sentence,
            missing_sentence,
            coverage_line,
            ALERTS_NEUTRALITY_NOTE_ES,
        ]
    ).lower()
    assert "dato inusual para revisar" in ALERTS_NEUTRALITY_NOTE_ES.lower()
    assert "no constituye una opinión" in ALERTS_NEUTRALITY_NOTE_ES.lower()
    for forbidden in ("riesgo", "bueno", "malo", "recomienda", "recomendación"):
        assert forbidden not in all_texts


def test_ranking_follows_its_reviewed_definition_and_not_the_defaults() -> None:
    document = load_analytics_config(DEFAULT_ANALYTICS_PATH).document
    assert document is not None
    shipped = ranking_definition_for_metric(document, "loans_to_deposits")
    assert shipped is not None
    rows = (
        _model(institution_code="bank_a", observation_id=1, metric_value="0.90"),
        _model(
            institution_code="bank_b",
            observation_id=2,
            metric_value="0.80",
            comparability="HARMONIZED",
        ),
    )
    month = date(2026, 6, 30)
    assert month_bank_ranking(rows, month, shipped).reason == "not_enough_banks"

    wider = shipped.model_copy(
        update={"comparability": (Comparability.EXACT, Comparability.HARMONIZED)}
    )
    assert len(month_bank_ranking(rows, month, wider).entries) == 2
    stricter = wider.model_copy(update={"minimum_banks": 3})
    assert month_bank_ranking(rows, month, stricter).reason == "not_enough_banks"

    draft = document.model_copy(
        update={
            "rankings": (shipped.model_copy(update={"lifecycle": DefinitionLifecycle.RETIRED}),)
        }
    )
    assert ranking_definition_for_metric(draft, "loans_to_deposits") is None


_ALERT_MONTHS = [_month_end(2025 + (4 + n) // 12, (4 + n) % 12 + 1) for n in range(14)]


def _ratio_rows(
    metric_code: str, inputs: list[tuple[int, int]], *, last_comparability: str = "EXACT"
) -> list[PublishedMetric]:
    """Fourteen months up to June 2026 with the given numerators and denominators."""
    growth = metric_code.endswith("_yoy_growth")
    rows: list[PublishedMetric] = []
    for number, (month, (top, bottom)) in enumerate(zip(_ALERT_MONTHS, inputs, strict=True), 1):
        value = Fraction(top, bottom) - (1 if growth else 0)
        raw = _raw_row(
            metric_code=metric_code,
            period_end=month.isoformat(),
            observation_id=number,
            metric_value=f"{round_half_even(value, 18):f}",
            comparability=last_comparability if month == _ALERT_MONTHS[-1] else "EXACT",
        )
        roles = ("current", "base") if growth else ("numerator", "denominator")
        concepts = ("gross_loans", "gross_loans" if growth else "traditional_deposits")
        base_month = _month_end(month.year - 1, month.month) if growth else month
        raw["inputs"] = [
            {
                **_raw_input(role=role, concept_code=concept, value=str(amount)),
                "institution_code": "bank_alpha",
                "period_end": period.isoformat(),
            }
            for role, concept, amount, period in zip(
                roles, concepts, (top, bottom), (month, base_month), strict=True
            )
        ]
        rows.append(PublishedMetric.model_validate(raw))
    return rows


def _alert_texts(rows: list[PublishedMetric]) -> dict[str, str]:
    document = load_analytics_config(DEFAULT_ANALYTICS_PATH).document
    assert document is not None
    texts: dict[str, str] = {}
    for alert in month_alerts(rows, _ALERT_MONTHS[-1], document).alerts:
        driver = alert_ratio_driver(rows, alert, document)
        assert driver is not None
        texts[alert.alert_code] = (
            format_alert_sentence_es(alert, bank_label="Banco Alfa", metric_fallback_label="")
            + " "
            + format_driver_sentence_es(driver, metric_institution_code="bank_alpha")
        )
    return texts


def test_alert_texts_give_the_direction_of_the_change_and_of_each_input() -> None:
    steady = [(900 + n, 1000) for n in range(13)]

    fall = _alert_texts(_ratio_rows("loans_to_deposits", [*steady, (920, 1150)]))
    assert fall == {
        "historical_extreme": (
            "Banco Alfa: la relación créditos / depósitos se ubicó en el percentil histórico 3.6 "
            "(14 de 36 meses), igual o inferior al umbral de 5. En el mes el indicador bajó 11.20 "
            "puntos porcentuales: la cartera del banco subió (efecto +0.75) y la captación del "
            "banco subió (efecto -11.95). Cifras redondeadas por separado."
        ),
        "largest_monthly_change": (
            "Banco Alfa: la relación créditos / depósitos bajó 11.20 puntos porcentuales, su mayor "
            "cambio mensual entre 13 comparables (ventana de 36 meses). En el mes el indicador "
            "bajó 11.20 puntos porcentuales: la cartera del banco subió (efecto +0.75) y la "
            "captación del banco subió (efecto -11.95). Cifras redondeadas por separado."
        ),
    }

    rise = _alert_texts(_ratio_rows("loans_to_deposits", [*steady, (912, 950)]))
    assert "percentil histórico 96.4 (14 de 36 meses), igual o superior al umbral de 95" in (
        rise["historical_extreme"]
    )
    assert "la cartera del banco no cambió (efecto 0.00) y la captación del banco bajó" in (
        rise["historical_extreme"]
    )
    assert "subió 4.80 puntos porcentuales, su mayor" in rise["largest_monthly_change"]

    growth_rows = [(1100 + n, 1000) for n in range(13)]
    growth = _alert_texts(_ratio_rows("loans_yoy_growth", [*growth_rows, (1050, 1040)]))
    assert growth["historical_extreme"].endswith(
        "En el mes el indicador bajó 10.24 puntos porcentuales: la cartera del mes bajó "
        "(efecto -6.08) y la cartera del año anterior subió (efecto -4.16). "
        "Cifras redondeadas por separado."
    )


def test_an_approximate_value_never_raises_an_alert() -> None:
    steady = [(900 + n, 1000) for n in range(13)]
    rows = _ratio_rows("loans_to_deposits", [*steady, (920, 1150)], last_comparability="PROXY")
    assert _alert_texts(rows) == {}


def _row_with_base_inputs(
    *,
    metric_code: str = "loans_to_deposits",
    institution_code: str = "bank_alpha",
    period_end: str = "2026-06-30",
    observation_id: int = 1,
    metric_value: str = "0.9",
    inputs: list[tuple[str, str, str]] | None = None,
) -> PublishedMetric:
    raw = _raw_row(
        metric_code=metric_code,
        institution_code=institution_code,
        period_end=period_end,
        observation_id=observation_id,
        metric_value=metric_value,
    )
    raw["inputs"] = [
        {
            **_raw_input(role=role, value=value),
            "unit_code": unit_code,
            "reported_fact_id": observation_id * 10 + index,
        }
        for index, (role, value, unit_code) in enumerate(
            inputs
            or [
                ("denominator", "1000000000", "MXN"),
                ("numerator", "900000000", "MXN"),
            ]
        )
    ]
    return PublishedMetric.model_validate(raw)


def test_split_low_amounts_uses_exact_sum_and_checks_inputs() -> None:
    document = load_analytics_config(DEFAULT_ANALYTICS_PATH).document
    assert document is not None

    below = _row_with_base_inputs(
        observation_id=1,
        inputs=[
            ("denominator", "249999999.99", "MXN"),
            ("numerator", "200000000", "MXN"),
        ],
    )
    equal = _row_with_base_inputs(
        observation_id=2,
        inputs=[
            ("denominator", "250000000.00", "MXN"),
            ("numerator", "200000000", "MXN"),
        ],
    )
    above = _row_with_base_inputs(
        observation_id=3,
        inputs=[
            ("denominator", "250000000.01", "MXN"),
            ("numerator", "200000000", "MXN"),
        ],
    )
    visible, hidden = split_low_amounts((below, equal, above), document)
    assert [row.metric_observation_id for row in visible] == [2, 3]
    assert [row.metric_observation_id for row in hidden] == [1]

    # A metric without the rule is always visible, including market shares.
    market_share = _row_with_base_inputs(
        metric_code="loans_market_share",
        observation_id=4,
        inputs=[
            ("denominator", "1", "MXN"),
            ("numerator", "1", "MXN"),
        ],
    )
    other_metric = _row_with_base_inputs(
        metric_code="other_metric",
        observation_id=5,
        inputs=[("denominator", "1", "MXN")],
    )
    visible, hidden = split_low_amounts((market_share, other_metric), document)
    assert visible == (market_share, other_metric)
    assert hidden == ()

    # Delinquency uses the exact sum of both base roles.
    delinquency_below = _row_with_base_inputs(
        metric_code="delinquency_ratio",
        observation_id=6,
        inputs=[
            ("stage_3", "100000000", "MXN"),
            ("stages_1_2", "149999999.99", "MXN"),
        ],
    )
    delinquency_equal = _row_with_base_inputs(
        metric_code="delinquency_ratio",
        observation_id=7,
        inputs=[
            ("stage_3", "100000000", "MXN"),
            ("stages_1_2", "150000000", "MXN"),
        ],
    )
    visible, hidden = split_low_amounts((delinquency_below, delinquency_equal), document)
    assert visible == (delinquency_equal,)
    assert hidden == (delinquency_below,)

    # Growth uses only the base role.
    growth_hidden = _row_with_base_inputs(
        metric_code="loans_yoy_growth",
        observation_id=8,
        inputs=[
            ("current", "900000000", "MXN"),
            ("base", "249999999.99", "MXN"),
        ],
    )
    visible, hidden = split_low_amounts((growth_hidden,), document)
    assert visible == ()
    assert hidden == (growth_hidden,)

    # Missing or duplicated base roles and a wrong unit fail closed.
    missing_role = _row_with_base_inputs(
        metric_code="delinquency_ratio",
        observation_id=9,
        inputs=[
            ("stage_3", "300000000", "MXN"),
        ],
    )
    with pytest.raises(DashboardDataError, match="Missing base role stages_1_2"):
        split_low_amounts((missing_role,), document)

    duplicate_role = _row_with_base_inputs(
        observation_id=10,
        inputs=[
            ("denominator", "250000000", "MXN"),
            ("denominator", "250000000", "MXN"),
        ],
    )
    with pytest.raises(DashboardDataError, match="Duplicate base role denominator"):
        split_low_amounts((duplicate_role,), document)

    wrong_unit = _row_with_base_inputs(
        observation_id=11,
        inputs=[
            ("denominator", "300000000", "USD"),
            ("numerator", "200000000", "MXN"),
        ],
    )
    with pytest.raises(DashboardDataError, match="must use MXN"):
        split_low_amounts((wrong_unit,), document)


def _twelve_balance_inputs(total: Decimal) -> list[tuple[str, str, str]]:
    fixed = [Decimal("200000000") + Decimal(index) * Decimal("1000000") for index in range(11)]
    balances = [*fixed, total - sum(fixed, Decimal(0))]
    assert len(set(balances)) == 12
    return [
        (f"balance_m{index:02d}", format(value, "f"), "MXN")
        for index, value in enumerate(balances)
    ]


@pytest.mark.parametrize("metric_code", ["return_on_assets", "return_on_equity"])
def test_split_low_amounts_uses_average_of_twelve_balances(metric_code: str) -> None:
    document = load_analytics_config(DEFAULT_ANALYTICS_PATH).document
    assert document is not None

    below = _row_with_base_inputs(
        metric_code=metric_code,
        observation_id=1,
        inputs=_twelve_balance_inputs(Decimal("2999999999.99")),
    )
    equal = _row_with_base_inputs(
        metric_code=metric_code,
        observation_id=2,
        inputs=_twelve_balance_inputs(Decimal("3000000000.00")),
    )
    above = _row_with_base_inputs(
        metric_code=metric_code,
        observation_id=3,
        inputs=_twelve_balance_inputs(Decimal("3000000000.01")),
    )
    visible, hidden = split_low_amounts((below, equal, above), document)
    assert visible == (equal, above)
    assert hidden == (below,)


def test_minimum_amount_note_is_built_from_the_configured_amount() -> None:
    document = load_analytics_config(DEFAULT_ANALYTICS_PATH).document
    assert document is not None
    digest = analytics_definition_hash(document.minimum_amounts[0])[:12]
    assert format_minimum_amount_note_es(document, "loans_to_deposits") == (
        "No se muestra el indicador de un banco cuando el monto entre el que se divide es "
        f"menor a 250 millones de pesos. Regla `minimum_ratio_base` v2 ({digest})."
    )
    assert format_minimum_amount_note_es(document, "delinquency_ratio") is not None
    assert format_minimum_amount_note_es(document, "return_on_assets") is not None
    assert format_minimum_amount_note_es(document, "return_on_equity") is not None
    assert format_minimum_amount_note_es(document, "loans_market_share") is None
    assert format_minimum_amount_note_es(document, "unknown_metric") is None

    changed = document.minimum_amounts[0].model_copy(
        update={"minimum_amount": Decimal("500000000")}
    )
    custom_document = document.model_copy(update={"minimum_amounts": (changed,)})
    assert "500 millones de pesos" in (
        format_minimum_amount_note_es(custom_document, "loans_to_deposits") or ""
    )
    other_amount = document.minimum_amounts[0].model_copy(
        update={"minimum_amount": Decimal("250500000")}
    )
    other_document = document.model_copy(update={"minimum_amounts": (other_amount,)})
    assert "250,500,000 pesos" in (
        format_minimum_amount_note_es(other_document, "loans_to_deposits") or ""
    )


def test_month_alerts_moves_hidden_low_amount_checks_to_not_evaluated() -> None:
    document = load_analytics_config(DEFAULT_ANALYTICS_PATH).document
    assert document is not None
    target = date(2026, 6, 30)
    visible = (
        _row_with_base_inputs(
            institution_code="bank_a",
            period_end="2026-05-31",
            observation_id=1,
            metric_value="0.8",
        ),
        _row_with_base_inputs(
            institution_code="bank_a",
            period_end="2026-06-30",
            observation_id=2,
            metric_value="0.9",
        ),
        _row_with_base_inputs(
            institution_code="bank_b",
            period_end="2026-05-31",
            observation_id=3,
            metric_value="0.8",
        ),
    )
    hidden = (
        _row_with_base_inputs(
            institution_code="bank_b",
            period_end="2026-06-30",
            observation_id=4,
            metric_value="0.7",
            inputs=[
                ("denominator", "100000000", "MXN"),
                ("numerator", "70000000", "MXN"),
            ],
        ),
        _row_with_base_inputs(
            institution_code="bank_c",
            period_end="2026-06-30",
            observation_id=5,
            metric_value="0.6",
            inputs=[
                ("denominator", "100000000", "MXN"),
                ("numerator", "60000000", "MXN"),
            ],
        ),
    )

    result = month_alerts(visible, target, document, hidden=hidden)
    assert not any(isinstance(alert.facts, MissingValueFacts) for alert in result.alerts)
    low_amount = [
        (item.alert_code, item.metric_code, item.institution_code, item.reason)
        for item in result.not_evaluated
        if item.reason == "low_amount"
    ]
    assert low_amount == [
        ("historical_extreme", "loans_to_deposits", "bank_b", "low_amount"),
        ("historical_extreme", "loans_to_deposits", "bank_c", "low_amount"),
        ("largest_monthly_change", "loans_to_deposits", "bank_b", "low_amount"),
        ("largest_monthly_change", "loans_to_deposits", "bank_c", "low_amount"),
        ("missing_value", "loans_to_deposits", "bank_b", "low_amount"),
        ("missing_value", "loans_to_deposits", "bank_c", "low_amount"),
    ]
    # bank_c is covered only through its hidden row and is still checked.
    bank_c_reasons = [
        (item.alert_code, item.reason)
        for item in result.not_evaluated
        if item.institution_code == "bank_c"
    ]
    assert ("missing_value", "low_amount") in bank_c_reasons
    assert result.total_checks == result.evaluated_checks + len(result.not_evaluated)
    keys = [
        (item.alert_code, item.metric_code, item.institution_code)
        for item in result.not_evaluated
    ]
    assert keys == sorted(keys)

    reasons_md = format_alerts_not_evaluated_es(
        result,
        bank_labels={"bank_a": "Banco A", "bank_b": "Banco B", "bank_c": "Banco C"},
        metric_fallbacks={"loans_to_deposits": "Loans to deposits"},
    )
    assert "Monto muy bajo para calcular" in reasons_md


def test_percentile_texts_name_hidden_months_as_low_amount_not_missing() -> None:
    document = load_analytics_config(DEFAULT_ANALYTICS_PATH).document
    assert document is not None
    definition = percentile_definition_for_metric(document, "loans_yoy_growth")
    assert definition is not None
    months = [
        "2025-05-31",
        "2025-06-30",
        "2025-07-31",
        "2025-09-30",
        "2025-10-31",
        "2025-11-30",
        "2025-12-31",
        "2026-01-31",
        "2026-02-28",
        "2026-03-31",
        "2026-04-30",
        "2026-05-31",
        "2026-06-30",
    ]
    rows = tuple(
        _model(
            metric_code="loans_yoy_growth",
            institution_code="bank_a",
            period_end=month,
            observation_id=index + 1,
            metric_value=f"0.{index + 1:02d}",
        )
        for index, month in enumerate(months)
    )
    computed = bank_historical_percentile(rows, "bank_a", date(2026, 6, 30), definition)
    hidden_month = date(2025, 8, 31)
    assert format_percentile_missing_months_es(
        computed, low_amount_months=(hidden_month,)
    ) == (
        "Meses con monto muy bajo para calcular dentro de la ventana histórica: "
        "agosto 2025."
    )
    detail = format_percentile_definition_es(
        definition, computed, low_amount_months=(hidden_month,)
    )
    assert "Meses con monto muy bajo para calcular en la ventana:** agosto 2025" in detail
    assert "Meses sin dato en la ventana" not in detail

    target_hidden = bank_historical_percentile(
        rows[:-1], "bank_a", date(2026, 6, 30), definition
    )
    summary = format_percentile_summary_es(
        target_hidden,
        definition,
        low_amount_months=(date(2026, 6, 30),),
    )
    assert LOW_AMOUNT_TEXT_ES in summary
    assert "no hay dato publicado" not in summary
    missing_text = format_percentile_missing_months_es(
        target_hidden, low_amount_months=(date(2026, 6, 30),)
    )
    assert missing_text is not None
    assert "Meses sin dato dentro de la ventana histórica: agosto 2025." in missing_text
    assert (
        "Meses con monto muy bajo para calcular dentro de la ventana histórica: "
        "junio 2026." in missing_text
    )


def test_a_gap_in_the_previous_month_is_said_in_place_of_the_drivers() -> None:
    steady = [(900 + n, 1000) for n in range(13)]
    rows = _ratio_rows("loans_to_deposits", [*steady, (920, 1150)])
    del rows[-2]
    assert _alert_texts(rows)["historical_extreme"].endswith(
        "El cambio del mes no se puede descomponer: falta el dato del mes anterior."
    )

@pytest.mark.parametrize("current", ["visible", "hidden", "absent"])
def test_month_alerts_name_a_previous_month_hidden_by_its_amount(current: str) -> None:
    document = load_analytics_config(DEFAULT_ANALYTICS_PATH).document
    assert document is not None
    low = [("denominator", "100000000", "MXN"), ("numerator", "70000000", "MXN")]
    before = _row_with_base_inputs(
        institution_code="bank_b",
        period_end="2026-05-31",
        observation_id=1,
        metric_value="0.7",
        inputs=low,
    )
    now = _row_with_base_inputs(
        institution_code="bank_b",
        period_end="2026-06-30",
        observation_id=2,
        metric_value="0.7",
    )
    visible = (now,) if current == "visible" else ()
    hidden = (before, now) if current == "hidden" else (before,)

    result = month_alerts(visible, date(2026, 6, 30), document, hidden=hidden)

    reasons = {
        item.alert_code: item.reason
        for item in result.not_evaluated
        if item.metric_code == "loans_to_deposits"
    }
    expected = "low_amount" if current == "hidden" else "low_amount_previous_month"
    rule = "missing_value" if current == "absent" else "largest_monthly_change"
    assert reasons[rule] == expected
    assert "missing_previous_month" not in reasons.values()
    assert not result.alerts


def test_month_csv_keeps_a_hidden_bank_without_its_value() -> None:
    row = _row_with_base_inputs(
        institution_code="bank_b", period_end="2026-06-30", observation_id=1, metric_value="0.7"
    )
    lines = list(csv.DictReader(io.StringIO(build_month_csv((), (row,)))))
    assert [(line["institution_code"], line["metric_value"]) for line in lines] == [("bank_b", "")]
    assert lines[0]["display_value"] == "monto muy bajo para calcular"


def test_load_published_metric_light_inputs_rejects_more_inputs_than_expected() -> None:
    raw = _raw_row()
    raw["inputs"] = [
        *raw["inputs"],
        {
            **_raw_input(role="extra_role", value="1"),
        },
    ]

    with httpx.Client(transport=httpx.MockTransport(_mock_metrics_handler([raw]))) as client:
        loaded = load_published_metrics(client, BASE_URL, PUBLISHABLE_KEY)
        expected_count, expected_newest = snapshot_metadata(loaded)
        with pytest.raises(DashboardDataError, match="more inputs than expected"):
            load_published_metric_light_inputs(
                client,
                BASE_URL,
                PUBLISHABLE_KEY,
                metric_code="loans_to_deposits",
                expected_count=expected_count,
                expected_newest_published_at=expected_newest,
            )


def test_split_low_amounts_uses_exact_light_inputs_and_keeps_checks() -> None:
    document = load_analytics_config(DEFAULT_ANALYTICS_PATH).document
    assert document is not None
    raw = _raw_row(
        metric_code="loans_to_deposits",
        institution_code="bank_alpha",
        observation_id=1,
        metric_value="0.9",
    )
    raw["inputs"] = [
        {**_raw_input(role="denominator", value="249999999.99"), "unit_code": "MXN"},
        {**_raw_input(role="numerator", value="224999999.99"), "unit_code": "MXN"},
    ]
    loaded = _load_with_light_inputs([raw])
    visible, hidden = split_low_amounts(loaded, document)
    assert visible == ()
    assert hidden == loaded

    raw["inputs"][0]["value"] = "250000000.00"
    loaded_equal = _load_with_light_inputs([raw])
    visible, hidden = split_low_amounts(loaded_equal, document)
    assert visible == loaded_equal
    assert hidden == ()

    raw["inputs"][0]["unit_code"] = "USD"
    loaded_wrong_unit = _load_with_light_inputs([raw])
    with pytest.raises(DashboardDataError, match="must use MXN"):
        split_low_amounts(loaded_wrong_unit, document)

    duplicate = _raw_row(observation_id=2, metric_value="0.9")
    duplicate["inputs"] = [
        {**_raw_input(role="denominator", value="250000000"), "unit_code": "MXN"},
        {**_raw_input(role="denominator", value="250000000"), "unit_code": "MXN"},
    ]
    loaded_duplicate = _load_with_light_inputs([duplicate])
    with pytest.raises(DashboardDataError, match="Duplicate base role denominator"):
        split_low_amounts(loaded_duplicate, document)

    missing = _raw_row(observation_id=3, metric_value="0.9")
    missing["inputs"] = [
        {**_raw_input(role="numerator", value="250000000"), "unit_code": "MXN"},
    ]
    loaded_missing = _load_with_light_inputs([missing])
    with pytest.raises(DashboardDataError, match="Missing base role denominator"):
        split_low_amounts(loaded_missing, document)


def test_load_published_metric_detail_requests_exact_key_and_validates() -> None:
    raw = _raw_row(observation_id=7, metric_value="0.986299289879092689")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _postgrest_metrics_response([raw], request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        row = load_published_metric_detail(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            metric_code="loans_to_deposits",
            institution_code="bank_alpha",
            period_end=date(2026, 6, 30),
            expected_metric_value=Decimal("0.986299289879092689"),
            expected_published_at=datetime(2026, 6, 30, 18, 30, tzinfo=UTC),
            expected_metric_definition_version=1,
        )

    assert len(seen) == 1
    request = seen[0]
    assert request.url.params["select"] == ",".join(PUBLIC_METRIC_COLUMNS)
    assert request.url.params["metric_code"] == "eq.loans_to_deposits"
    assert request.url.params["institution_code"] == "eq.bank_alpha"
    assert request.url.params["period_end"] == "eq.2026-06-30"
    assert request.url.params["limit"] == "2"
    assert request.headers["apikey"] == PUBLISHABLE_KEY
    assert "authorization" not in request.headers
    assert row.inputs[0].source_locator["member"] == "sh_datos_40.csv"
    assert row.metric_value == Decimal("0.986299289879092689")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("metric_value", "0.986299289879092690"),
        ("published_at", "2026-06-30T19:30:00+00:00"),
        ("metric_definition_version", 2),
    ],
)
def test_load_published_metric_detail_rejects_a_changed_publication(
    field: str, value: Any
) -> None:
    raw = _raw_row()
    raw[field] = value

    with (
        httpx.Client(
            transport=httpx.MockTransport(_mock_metrics_handler([raw]))
        ) as client,
        pytest.raises(DashboardDataError, match="changed repeatedly during loading"),
    ):
        load_published_metric_detail(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            metric_code="loans_to_deposits",
            institution_code="bank_alpha",
            period_end=date(2026, 6, 30),
            expected_metric_value=Decimal("0.986299289879092689"),
            expected_published_at=datetime(2026, 6, 30, 18, 30, tzinfo=UTC),
            expected_metric_definition_version=1,
        )


def test_load_published_metric_detail_missing_row_is_a_changed_publication() -> None:
    with (
        httpx.Client(transport=httpx.MockTransport(_mock_metrics_handler([]))) as client,
        pytest.raises(DashboardDataError, match="changed repeatedly during loading"),
    ):
        load_published_metric_detail(
            client,
            BASE_URL,
            PUBLISHABLE_KEY,
            metric_code="loans_to_deposits",
            institution_code="bank_alpha",
            period_end=date(2026, 6, 30),
            expected_metric_value=Decimal("0.986299289879092689"),
            expected_published_at=datetime(2026, 6, 30, 18, 30, tzinfo=UTC),
            expected_metric_definition_version=1,
        )


def test_load_published_metrics_parallel_pages_are_deterministic_and_bounded() -> None:
    all_rows = [
        _raw_row(
            metric_code="loans_market_share",
            institution_code=f"bank_{idx:02d}",
            institution_label=f"Banco {idx}",
            observation_id=idx + 1,
            metric_value=f"0.{idx + 1}23456789012345678",
        )
        for idx in range(11)
    ]
    lock = threading.Lock()
    active = 0
    max_active = 0
    main_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, max_active, main_calls
        if request.url.params.get("select") == "published_at":
            return _postgrest_metrics_response(all_rows, request)
        with lock:
            active += 1
            max_active = max(max_active, active)
            main_calls += 1
            offset = int(request.url.params["offset"])
        try:
            # Make the first page slower; reading in order must still be deterministic.
            time.sleep(0.03 if offset == 0 else 0.005)
            return _postgrest_metrics_response(all_rows, request)
        finally:
            with lock:
                active -= 1

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        loaded = load_published_metrics(client, BASE_URL, PUBLISHABLE_KEY, page_size=2)

    assert main_calls == 6
    assert 1 < max_active <= 4
    assert [row.institution_code for row in loaded] == [
        f"bank_{idx:02d}" for idx in range(11)
    ]

def _detail_expectations(
    raws: list[dict[str, Any]],
) -> tuple[Any, ...]:
    return tuple(
        metric_detail_expectation(PublishedMetric.model_validate(raw)) for raw in raws
    )


def test_load_published_metric_details_one_request_per_metric_and_drops_unasked() -> None:
    def metric_rows(metric_code: str, start_id: int) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for institution in ("bank_a", "bank_b", "bank_c"):
            for period in ("2026-04-30", "2026-05-31"):
                raw = _raw_row(
                    metric_code=metric_code,
                    institution_code=institution,
                    institution_label=f"Banco {institution[-1].upper()}",
                    period_end=period,
                    observation_id=start_id,
                    metric_value=f"0.{start_id + 100}",
                )
                rows.append(raw)
                start_id += 1
        return rows

    dataset = [
        *metric_rows("loans_to_deposits", 1),
        *metric_rows("loans_market_share", 20),
    ]
    # Asked rows are a subset of the cross product matched by institution_code and period_end.
    asked = [
        dataset[0],  # bank_a / 2026-04-30
        dataset[3],  # bank_b / 2026-05-31
        dataset[5],  # bank_c / 2026-05-31
        dataset[6],  # loans_market_share bank_a / 2026-04-30
        dataset[11],  # loans_market_share bank_c / 2026-05-31
    ]
    # Unasked cross-product rows must be dropped even if their values differ.
    for raw in dataset:
        if raw not in asked:
            raw["metric_value"] = "0.999999999999999999"
            raw["published_at"] = "2026-06-30T19:30:00+00:00"
            raw["metric_definition_version"] = 9
    seen: list[httpx.Request] = []
    base_handler = _mock_metrics_handler(dataset)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return base_handler(request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        loaded = load_published_metric_details(
            client, BASE_URL, PUBLISHABLE_KEY, _detail_expectations(asked)
        )

    detail_requests = [
        request
        for request in seen
        if request.url.params.get("select") == ",".join(PUBLIC_METRIC_COLUMNS)
    ]
    assert len(detail_requests) == 2
    by_metric = {request.url.params["metric_code"]: request for request in detail_requests}
    assert set(by_metric) == {"eq.loans_to_deposits", "eq.loans_market_share"}
    assert by_metric["eq.loans_to_deposits"].url.params["institution_code"] == (
        "in.(bank_a,bank_b,bank_c)"
    )
    assert by_metric["eq.loans_market_share"].url.params["institution_code"] == (
        "in.(bank_a,bank_c)"
    )
    for request in detail_requests:
        assert request.url.params["period_end"] == "in.(2026-04-30,2026-05-31)"
        assert request.url.params["limit"] == "1000"
        assert request.url.params["offset"] == "0"
        assert request.headers["prefer"] == "count=exact"
    assert [
        (row.metric_code, row.institution_code, row.period_end.isoformat())
        for row in loaded
    ] == [
        (raw["metric_code"], raw["institution_code"], raw["period_end"]) for raw in asked
    ]
    assert all(row.inputs and row.inputs[0].source_locator for row in loaded)


@pytest.mark.parametrize("case", ["missing", "duplicated"])
def test_load_published_metric_details_requires_each_asked_key_once(case: str) -> None:
    raw = _raw_row()
    expectation = metric_detail_expectation(PublishedMetric.model_validate(raw))

    def handler(request: httpx.Request) -> httpx.Response:
        if case == "missing":
            return httpx.Response(
                200,
                content=b"[]",
                headers={"Content-Range": "*/0"},
                request=request,
            )
        return httpx.Response(
            200,
            content=_json_array_with_raw_numbers([raw, raw]),
            headers={"Content-Range": "0-1/2"},
            request=request,
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(DashboardDataError, match="changed repeatedly during loading"),
    ):
        load_published_metric_details(client, BASE_URL, PUBLISHABLE_KEY, (expectation,))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("metric_value", "0.986299289879092690"),
        ("published_at", "2026-06-30T19:30:00+00:00"),
        ("metric_definition_version", 2),
    ],
)
def test_load_published_metric_details_rejects_a_changed_row_in_the_batch(
    field: str, value: Any
) -> None:
    raw = _raw_row()
    expectation = metric_detail_expectation(PublishedMetric.model_validate(raw))
    changed = {**raw, field: value}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_json_array_with_raw_numbers([changed]),
            headers={"Content-Range": "0-0/1"},
            request=request,
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(DashboardDataError, match="changed repeatedly during loading"),
    ):
        load_published_metric_details(client, BASE_URL, PUBLISHABLE_KEY, (expectation,))


def test_load_published_metric_details_pages_and_bounds_parallel_requests() -> None:
    dataset = [
        _raw_row(
            metric_code="loans_to_deposits",
            institution_code=f"bank_{index:02d}",
            institution_label=f"Banco {index}",
            observation_id=index + 1,
            metric_value=f"0.{index + 1}",
        )
        for index in range(9)
    ]
    expectations = _detail_expectations(dataset)
    lock = threading.Lock()
    active = 0
    max_active = 0
    offsets: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            offsets.append(int(request.url.params.get("offset", "0")))
        try:
            time.sleep(0.01)
            return _postgrest_metrics_response(dataset, request)
        finally:
            with lock:
                active -= 1

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        loaded = load_published_metric_details(
            client, BASE_URL, PUBLISHABLE_KEY, expectations, page_size=2
        )

    assert sorted(offsets) == [0, 2, 4, 6, 8]
    assert 1 < max_active <= 4
    assert [row.metric_observation_id for row in loaded] == list(range(1, 10))


def test_load_published_metric_light_inputs_rejects_dataset_metadata_drift() -> None:
    raw = _raw_row()
    with httpx.Client(
        transport=httpx.MockTransport(_mock_metrics_handler([raw]))
    ) as client:
        loaded = load_published_metrics(client, BASE_URL, PUBLISHABLE_KEY)
        expected_count, expected_newest = snapshot_metadata(loaded)
        with pytest.raises(DashboardDataError, match="changed repeatedly during loading"):
            load_published_metric_light_inputs(
                client,
                BASE_URL,
                PUBLISHABLE_KEY,
                metric_code="loans_to_deposits",
                expected_count=expected_count + 1,
                expected_newest_published_at=expected_newest,
            )
        with pytest.raises(DashboardDataError, match="changed repeatedly during loading"):
            load_published_metric_light_inputs(
                client,
                BASE_URL,
                PUBLISHABLE_KEY,
                metric_code="loans_to_deposits",
                expected_count=expected_count,
                expected_newest_published_at=datetime(
                    2026, 6, 30, 19, 30, tzinfo=UTC
                ),
            )


@pytest.mark.parametrize("metric_code", ["loans_to_deposits", "return_on_assets"])
def test_split_low_amounts_rejects_a_metric_without_loaded_light_inputs(
    metric_code: str,
) -> None:
    document = load_analytics_config(DEFAULT_ANALYTICS_PATH).document
    assert document is not None
    raw = _raw_row(metric_code=metric_code)
    with httpx.Client(
        transport=httpx.MockTransport(_mock_metrics_handler([raw]))
    ) as client:
        loaded = load_published_metrics(client, BASE_URL, PUBLISHABLE_KEY)
    assert loaded[0].light_inputs_loaded is False
    with pytest.raises(DashboardDataError, match=f"Light inputs for {metric_code} were not loaded"):
        split_low_amounts(loaded, document)

