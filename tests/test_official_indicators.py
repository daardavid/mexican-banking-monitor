"""Tests for official indicators storage, publication, and converters (ADR 0024)."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError, replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import psycopg
import pytest
from psycopg import errors, sql
from test_banxico_sie import _official_payload
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.ingestion.banxico_sie import parse_sie_response
from mx_bank_monitor.ingestion.cnbv_capital import (
    CapitalMonth,
    CapitalObservation,
    CapitalReconciledRow,
)
from mx_bank_monitor.ingestion.cnbv_sofipo import (
    SofipoCapitalResult,
    SofipoCapitalRow,
    SofipoSeriesResult,
    SofipoSeriesValue,
    SofipoTotalCheck,
)
from mx_bank_monitor.persistence.official_indicators import (
    IndicatorRecord,
    IndicatorSource,
    OfficialIndicatorsError,
    bank_capital_records,
    banxico_records,
    load_official_indicators,
    publish_official_indicators,
    sofipo_capital_records,
    sofipo_series_records,
)
from mx_bank_monitor.settings import Settings

runner = CliRunner()
GIT_SHA = "a" * 40


def _record(
    *,
    indicator_code: str = "bank_icap",
    subject_code: str = "bbva_mexico",
    value: Decimal | None = Decimal("12.50"),
    status: str = "verified_two_files",
    status_reason: str | None = None,
    category: str | None = "I",
    period_end: date = date(2024, 1, 31),
    sources: tuple[IndicatorSource, ...] | None = None,
) -> IndicatorRecord:
    return IndicatorRecord(
        indicator_code=indicator_code,
        subject_code=subject_code,
        subject_label="BBVA México",
        period_end=period_end,
        indicator_value=value,
        unit_code="percent",
        verification_status=status,
        status_reason=status_reason,
        category=category,
        sources=sources
        or (
            IndicatorSource(
                file_name="ICAP_BM_202401.pdf",
                sha256="b" * 64,
                locator="page 1, line 1",
            ),
        ),
    )


def _count(url: str, query: str, parameters: tuple[object, ...] = ()) -> int:
    with psycopg.connect(url) as connection:
        row = connection.execute(query, parameters).fetchone()
    assert row is not None and type(row[0]) is int
    return row[0]


def test_dataclasses_are_frozen() -> None:
    source = IndicatorSource("a.pdf", "b" * 64, "page 1")
    with pytest.raises(FrozenInstanceError):
        source.file_name = "c.pdf"  # type: ignore[misc]
    record = _record()
    with pytest.raises(FrozenInstanceError):
        record.indicator_value = Decimal("1")  # type: ignore[misc]


def test_bank_capital_records_include_three_ratios_and_skip_conflicts() -> None:
    observation_pdf = CapitalObservation(
        filename="ICAP_BM_202401.pdf",
        sha256="1" * 64,
        locator="page 1, line 5",
        kind="pdf",
    )
    observation_bulletin = CapitalObservation(
        filename="BE_BM_202402.xlsx",
        sha256="2" * 64,
        locator="Art_121!row 5",
        kind="bulletin",
    )
    row = CapitalReconciledRow(
        source_label="BBVA México",
        institution_code="bbva_mexico",
        ccf=Decimal("12.15"),
        ccb=Decimal("12.30"),
        icap=Decimal("12.45"),
        category="I",
        locator="Art_121!row 5",
        sha256="2" * 64,
        observations=(observation_bulletin, observation_pdf),
    )
    total = CapitalReconciledRow(
        source_label="Total Banca Múltiple",
        institution_code=None,
        ccf=Decimal("13.00"),
        ccb=Decimal("14.00"),
        icap=Decimal("15.00"),
        category=None,
        locator="Art_121!row 6",
        sha256="2" * 64,
        observations=(observation_bulletin, observation_pdf),
    )
    months = (
        CapitalMonth(
            period="202401",
            status="verified_two_files",
            files=("BE_BM_202402.xlsx", "ICAP_BM_202401.pdf"),
            rows=(row, total),
        ),
        CapitalMonth(
            period="202402",
            status="conflict",
            files=("ICAP_BM_202402.pdf",),
            rows=(),
            differences=("different ICAP",),
        ),
    )

    records = bank_capital_records(months)

    assert len(records) == 6
    by_key = {(item.subject_code, item.indicator_code): item for item in records}
    bbva_ccf = by_key[("bbva_mexico", "bank_ccf")]
    assert bbva_ccf.indicator_value == Decimal("12.15")
    assert bbva_ccf.unit_code == "percent"
    assert bbva_ccf.period_end == date(2024, 1, 31)
    assert bbva_ccf.verification_status == "verified_two_files"
    assert bbva_ccf.category == "I"
    assert bbva_ccf.sources == (
        IndicatorSource("BE_BM_202402.xlsx", "2" * 64, "Art_121!row 5"),
        IndicatorSource("ICAP_BM_202401.pdf", "1" * 64, "page 1, line 5"),
    )
    assert by_key[("banca_multiple_total", "bank_icap")].indicator_value == Decimal("15.00")
    assert by_key[("banca_multiple_total", "bank_icap")].category is None
    assert all(item.period_end == date(2024, 1, 31) for item in records)


def test_sofipo_series_records_map_concepts_to_mxn_indicators() -> None:
    result = SofipoSeriesResult(
        values=(
            SofipoSeriesValue(
                period="202401",
                company_code="027001",
                company_name="Alfa",
                concept="total_assets",
                value=Decimal("100.00"),
                locator=7,
            ),
        ),
        companies=(),
        failed_checks=(),
        record_count=1,
        source_file="SH_Sofipos.xlsm",
        source_sha256="c" * 64,
    )

    records = sofipo_series_records(result)

    assert len(records) == 1
    item = records[0]
    assert item.indicator_code == "sofipo_total_assets"
    assert item.subject_code == "027001"
    assert item.subject_label == "Alfa"
    assert item.period_end == date(2024, 1, 31)
    assert item.indicator_value == Decimal("100.00")
    assert item.unit_code == "MXN"
    assert item.verification_status == "verified"
    assert item.sources == (IndicatorSource("SH_Sofipos.xlsm", "c" * 64, "7"),)


def test_sofipo_capital_records_keep_missing_values_with_status_and_reason() -> None:
    result = SofipoCapitalResult(
        period="202401",
        rows=(
            SofipoCapitalRow(
                code="027001",
                printed_name="Alfa",
                net_capital=Decimal("1000"),
                requirement=Decimal("500"),
                nicap_percent=Decimal("200"),
                category="I",
                status="verified",
                reason=None,
                locator=1,
            ),
            SofipoCapitalRow(
                code="027002",
                printed_name="Beta",
                net_capital=None,
                requirement=None,
                nicap_percent=None,
                category="2",
                status="not_available",
                reason="requirement=n.d.;nicap=n.d.",
                locator=2,
            ),
        ),
        total_check=SofipoTotalCheck(
            printed_net_capital=None,
            printed_requirement=None,
            summed_net_capital=Decimal(0),
            summed_requirement=Decimal(0),
            net_capital_difference=None,
            requirement_difference=None,
            tolerance=Decimal(2),
            passed=None,
        ),
        failed_checks=(),
        source_file="ICAP_SOFIPOS_202401.pdf",
        source_sha256="d" * 64,
    )

    records = sofipo_capital_records(result)

    assert len(records) == 6
    by_key = {(item.subject_code, item.indicator_code): item for item in records}
    assert by_key[("027001", "sofipo_nicap")].unit_code == "percent"
    assert by_key[("027001", "sofipo_net_capital")].indicator_value == Decimal("1000")
    assert by_key[("027001", "sofipo_capital_requirement")].unit_code == "MXN"
    assert by_key[("027001", "sofipo_nicap")].category == "I"
    missing = by_key[("027002", "sofipo_nicap")]
    assert missing.indicator_value is None
    assert missing.verification_status == "not_available"
    assert missing.status_reason == "requirement=n.d.;nicap=n.d."
    assert missing.category == "2"
    assert missing.sources == (
        IndicatorSource("ICAP_SOFIPOS_202401.pdf", "d" * 64, "2"),
    )


def test_banxico_records_skip_missing_observations_and_add_annual_inflation() -> None:
    content = json.dumps(_official_payload()).encode("utf-8")
    response = parse_sie_response(content, source_file="response.json")

    records = banxico_records(response)
    by_key = {(item.indicator_code, item.period_end): item for item in records}

    cetes = by_key[("cetes_28d", date(2024, 1, 4))]
    assert cetes.subject_code == "mexico"
    assert cetes.unit_code == "percent"
    assert cetes.indicator_value == Decimal("11.25")
    assert cetes.verification_status == "reported"
    assert by_key[("udi", date(2024, 1, 1))].unit_code == "MXN_per_UDI"
    assert by_key[("inpc", date(2023, 1, 31))].unit_code == "index"
    assert ("udi", date(2024, 1, 2)) not in by_key
    assert ("cetes_28d", date(2024, 1, 11)) not in by_key
    assert ("inpc", date(2024, 4, 30)) not in by_key
    annual = by_key[("annual_inflation", date(2024, 1, 31))]
    assert annual.indicator_value == Decimal("8.25")
    assert annual.verification_status == "calculated"
    assert annual.unit_code == "percent"
    assert annual.sources == (
        IndicatorSource(
            "response.json", sha256(content).hexdigest(), "2024-01-01; base 2023-01-01"
        ),
    )


def test_first_load_and_reload_unchanged(migrated_database_url: str) -> None:
    records = (
        _record(),
        _record(
            indicator_code="sofipo_nicap",
            subject_code="027001",
            value=None,
            status="not_available",
            status_reason="requirement=0",
        ),
    )
    with psycopg.connect(migrated_database_url) as connection:
        first = load_official_indicators(connection, records, GIT_SHA)
    assert (first.inserted, first.revised, first.unchanged) == (2, 0, 0)
    assert (
        _count(migrated_database_url, "select count(*) from reported.official_indicator_values")
        == 2
    )
    assert (
        _count(
            migrated_database_url,
            "select count(*) from reported.official_indicator_values "
            "where git_sha = %s and revision = 1",
            (GIT_SHA,),
        )
        == 2
    )
    with psycopg.connect(migrated_database_url) as connection:
        second = load_official_indicators(connection, records, GIT_SHA)
    assert (second.inserted, second.revised, second.unchanged) == (0, 0, 2)
    assert (
        _count(migrated_database_url, "select count(*) from reported.official_indicator_values")
        == 2
    )


def test_changed_value_inserts_next_revision(migrated_database_url: str) -> None:
    with psycopg.connect(migrated_database_url) as connection:
        load_official_indicators(connection, [_record()], GIT_SHA)
        report = load_official_indicators(
            connection, [_record(value=Decimal("13.75"))], GIT_SHA
        )
    assert (report.inserted, report.revised, report.unchanged) == (0, 1, 0)
    rows = []
    with psycopg.connect(migrated_database_url) as connection:
        rows = connection.execute(
            "select revision, indicator_value from reported.official_indicator_values "
            "order by revision"
        ).fetchall()
    assert rows == [(1, Decimal("12.50")), (2, Decimal("13.75"))]


def test_single_file_never_replaces_two_file_value(migrated_database_url: str) -> None:
    with psycopg.connect(migrated_database_url) as connection:
        load_official_indicators(
            connection, [_record(value=Decimal("12.000"), status="verified_two_files")], GIT_SHA
        )
        within = load_official_indicators(
            connection, [_record(value=Decimal("12.004"), status="single_file")], GIT_SHA
        )
    assert (within.inserted, within.revised, within.unchanged) == (0, 0, 1)
    assert (
        _count(migrated_database_url, "select count(*) from reported.official_indicator_values")
        == 1
    )
    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(OfficialIndicatorsError, match="load both files"),
    ):
        load_official_indicators(
            connection,
            [_record(value=Decimal("12.006"), status="single_file")],
            GIT_SHA,
        )
    assert (
        _count(migrated_database_url, "select count(*) from reported.official_indicator_values")
        == 1
    )


def test_missing_value_never_replaces_stored_value(migrated_database_url: str) -> None:
    with psycopg.connect(migrated_database_url) as connection:
        load_official_indicators(connection, [_record()], GIT_SHA)
        with pytest.raises(OfficialIndicatorsError) as caught:
            load_official_indicators(
                connection,
                [_record(value=None, status="not_available", status_reason="missing")],
                GIT_SHA,
            )
    message = str(caught.value)
    assert "bank_icap" in message
    assert "bbva_mexico" in message
    assert "2024-01-31" in message
    assert (
        _count(migrated_database_url, "select count(*) from reported.official_indicator_values")
        == 1
    )


def test_reviewed_withdrawal_adds_a_revision_and_is_published(
    migrated_database_url: str,
) -> None:
    withdrawn = _record(value=None, status="not_available", status_reason="missing")
    with psycopg.connect(migrated_database_url, autocommit=True) as connection:
        load_official_indicators(connection, [_record()], GIT_SHA)
        publish_official_indicators(connection)
        report = load_official_indicators(connection, [withdrawn], GIT_SHA, accept_missing=True)
        assert (report.inserted, report.revised, report.unchanged) == (0, 1, 0)
        publish_official_indicators(connection)
        assert connection.execute(
            "select revision, indicator_value, verification_status "
            "from public.official_indicators_v1"
        ).fetchall() == [(2, None, "not_available")]
        assert connection.execute(
            "select count(*) from reported.official_indicator_values "
            "where indicator_value is not null"
        ).fetchone() == (1,)


def test_stored_keys_missing_from_the_input_are_counted_and_kept(
    migrated_database_url: str,
) -> None:
    other = replace(_record(), subject_code="other_bank", subject_label="Other")
    with psycopg.connect(migrated_database_url, autocommit=True) as connection:
        assert load_official_indicators(connection, [_record(), other], GIT_SHA).absent == 0
        report = load_official_indicators(connection, [_record()], GIT_SHA)
        assert (report.unchanged, report.absent) == (1, 1)
        months = [replace(_record(), period_end=date(2024, month, 28)) for month in (2, 3, 4)]
        load_official_indicators(connection, months, GIT_SHA)
        report = load_official_indicators(connection, [months[0], months[2]], GIT_SHA)
        assert (report.unchanged, report.absent) == (2, 1)
        publish_official_indicators(connection)
        assert connection.execute(
            "select count(*) from public.official_indicators_v1"
        ).fetchone() == (5,)


def test_a_row_without_a_code_names_its_file(migrated_database_url: str) -> None:
    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(OfficialIndicatorsError, match="no recognized code"),
    ):
        load_official_indicators(connection, [replace(_record(), subject_code="")], GIT_SHA)


def test_duplicate_keys_in_one_load_are_rejected(migrated_database_url: str) -> None:
    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(OfficialIndicatorsError, match="duplicate indicator key"),
    ):
        load_official_indicators(connection, [_record(), _record()], GIT_SHA)
    assert (
        _count(migrated_database_url, "select count(*) from reported.official_indicator_values")
        == 0
    )


def test_publish_and_republish(migrated_database_url: str) -> None:
    with psycopg.connect(migrated_database_url) as connection:
        load_official_indicators(
            connection,
            [_record(), _record(indicator_code="bank_ccf", value=Decimal("12.10"))],
            GIT_SHA,
        )
        first = publish_official_indicators(connection)
    assert (first.inserted, first.removed, first.unchanged) == (2, 0, 0)
    with psycopg.connect(migrated_database_url) as connection:
        before = connection.execute(
            "select indicator_code, revision, published_at from public.official_indicators_v1 "
            "order by indicator_code"
        ).fetchall()
    with psycopg.connect(migrated_database_url) as connection:
        second = publish_official_indicators(connection)
    assert (second.inserted, second.removed, second.unchanged) == (0, 0, 2)
    with psycopg.connect(migrated_database_url) as connection:
        after = connection.execute(
            "select indicator_code, revision, published_at from public.official_indicators_v1 "
            "order by indicator_code"
        ).fetchall()
    assert after == before

    with psycopg.connect(migrated_database_url) as connection:
        load_official_indicators(
            connection, [_record(value=Decimal("13.75"))], GIT_SHA
        )
        third = publish_official_indicators(connection)
    assert (third.inserted, third.removed, third.unchanged) == (1, 1, 1)
    with psycopg.connect(migrated_database_url) as connection:
        public_rows = connection.execute(
            "select indicator_code, revision, indicator_value "
            "from public.official_indicators_v1 order by indicator_code"
        ).fetchall()
    assert public_rows == [
        ("bank_ccf", 1, Decimal("12.10")),
        ("bank_icap", 2, Decimal("13.75")),
    ]


def test_private_table_is_append_only(migrated_database_url: str) -> None:
    with psycopg.connect(migrated_database_url) as connection:
        load_official_indicators(connection, [_record()], GIT_SHA)
    for statement in (
        "update reported.official_indicator_values set indicator_value = 1",
        "delete from reported.official_indicator_values",
    ):
        with (
            psycopg.connect(migrated_database_url) as connection,
            pytest.raises(errors.RaiseException, match="append-only"),
            connection.transaction(),
        ):
            connection.execute(statement)


def test_private_and_public_access_roles(migrated_database_url: str) -> None:
    with psycopg.connect(migrated_database_url) as connection:
        load_official_indicators(connection, [_record()], GIT_SHA)
        publish_official_indicators(connection)

    with psycopg.connect(migrated_database_url) as connection:
        for role in ("anon", "authenticated"):
            with connection.transaction():
                connection.execute(sql.SQL("set local role {}").format(sql.Identifier(role)))
                rows = connection.execute(
                    "select count(*) from public.official_indicators_v1"
                ).fetchone()
                assert rows == (1,)
            for statement in (
                "insert into public.official_indicators_v1 (indicator_code) values ('x')",
                "update public.official_indicators_v1 set indicator_value = 1",
                "delete from public.official_indicators_v1",
                "select 1 from reported.official_indicator_values",
            ):
                with pytest.raises(errors.InsufficientPrivilege), connection.transaction():
                    connection.execute(sql.SQL("set local role {}").format(sql.Identifier(role)))
                    connection.execute(statement)
        assert not connection.execute(
            "select has_table_privilege("
            "'service_role', 'reported.official_indicator_values', 'UPDATE, "
            "DELETE, TRUNCATE, REFERENCES, TRIGGER')"
        ).fetchone()[0]
        assert connection.execute(
            "select has_table_privilege("
            "'service_role', 'reported.official_indicator_values', 'SELECT')"
        ).fetchone()[0]
        assert connection.execute(
            "select has_table_privilege("
            "'service_role', 'reported.official_indicator_values', 'INSERT')"
        ).fetchone()[0]
        assert not connection.execute(
            "select has_table_privilege("
            "'service_role', 'reported.official_indicator_values', 'UPDATE')"
        ).fetchone()[0]


def test_failed_load_rolls_back_everything(migrated_database_url: str) -> None:
    bad = _record(
        indicator_code="bank_ccf",
        subject_code="banorte",
        value=Decimal("NaN"),
    )
    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(OfficialIndicatorsError, match="SQLSTATE 23514"),
    ):
        load_official_indicators(connection, [_record(), bad], GIT_SHA)
    assert (
        _count(migrated_database_url, "select count(*) from reported.official_indicator_values")
        == 0
    )


def test_cli_load_banxico_response_and_publish(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response_path = tmp_path / "response.json"
    response_path.write_bytes(json.dumps(_official_payload()).encode("utf-8"))
    settings = Settings(_env_file=None, database_url=migrated_database_url)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "resolve_git_sha", lambda _root: GIT_SHA)

    loaded = runner.invoke(
        cli.app,
        ["load-official-indicators", "--banxico-response", str(response_path)],
    )
    assert loaded.exit_code == 0, loaded.output
    assert "official indicators loaded: inserted=7 revised=0 unchanged=0 absent=0" in loaded.output
    published = runner.invoke(cli.app, ["publish-official-indicators"])
    assert published.exit_code == 0, published.output
    assert (
        "official indicators published: inserted=7 removed=0 unchanged=0" in published.output
    )


def test_cli_load_rejects_bad_source_before_writing(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response_path = tmp_path / "response.json"
    response_path.write_text("not json", encoding="utf-8")
    settings = Settings(_env_file=None, database_url=migrated_database_url)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "resolve_git_sha", lambda _root: GIT_SHA)

    failed = runner.invoke(
        cli.app,
        ["load-official-indicators", "--banxico-response", str(response_path)],
    )
    assert failed.exit_code == 1
    assert (
        _count(migrated_database_url, "select count(*) from reported.official_indicator_values")
        == 0
    )
    bad_options = runner.invoke(cli.app, ["load-official-indicators"])
    assert bad_options.exit_code != 0
