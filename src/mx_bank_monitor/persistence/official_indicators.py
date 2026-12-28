"""Official indicators that the official source already calculated (ADR 0024)."""

from __future__ import annotations

import calendar
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import psycopg
from psycopg import pq
from psycopg.types.json import Jsonb

from mx_bank_monitor.ingestion.banxico_sie import SieResponse, annual_inflation
from mx_bank_monitor.ingestion.cnbv_capital import CapitalMonth
from mx_bank_monitor.ingestion.cnbv_sofipo import SofipoCapitalResult, SofipoSeriesResult

type DatabaseConnection = psycopg.Connection[tuple[object, ...]]

_MEXICO_LABEL = "México"
_PUBLIC_COLUMNS = (
    "official_indicator_value_id, indicator_code, subject_code, subject_label, period_end, "
    "revision, indicator_value, unit_code, verification_status, status_reason, category, "
    "sources, loaded_at"
)


class OfficialIndicatorsError(RuntimeError):
    """Official indicators could not be loaded or published. The message is safe to show."""


@dataclass(frozen=True, slots=True)
class IndicatorSource:
    file_name: str
    sha256: str
    locator: str


@dataclass(frozen=True, slots=True)
class IndicatorRecord:
    indicator_code: str
    subject_code: str
    subject_label: str
    period_end: date
    indicator_value: Decimal | None
    unit_code: str
    verification_status: str
    status_reason: str | None
    category: str | None
    sources: tuple[IndicatorSource, ...]


@dataclass(frozen=True, slots=True)
class LoadReport:
    inserted: int
    revised: int
    unchanged: int
    absent: int = 0


@dataclass(frozen=True, slots=True)
class PublicationReport:
    inserted: int
    removed: int
    unchanged: int


def _month_end(period: str) -> date:
    if len(period) != 6 or not period.isdigit():
        raise ValueError(f"period must use YYYYMM format: {period!r}")
    year = int(period[:4])
    month = int(period[4:])
    return date(year, month, calendar.monthrange(year, month)[1])


def _last_day(day: date) -> date:
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def bank_capital_records(months: Iterable[CapitalMonth]) -> tuple[IndicatorRecord, ...]:
    """Convert reconciled bank capital months into ICAP, CCF, and CCB indicators."""
    records: list[IndicatorRecord] = []
    for month in months:
        if month.status == "conflict":
            continue
        period_end = _month_end(month.period)
        for row, disputed in [
            *((item, False) for item in month.rows),
            *((item, True) for item in month.disputed),
        ]:
            sources = tuple(
                IndicatorSource(
                    file_name=item.filename,
                    sha256=item.sha256,
                    locator=item.locator,
                )
                for item in row.observations
            )
            for indicator_code, value in (
                ("bank_ccf", row.ccf),
                ("bank_ccb", row.ccb),
                ("bank_icap", row.icap),
            ):
                records.append(
                    IndicatorRecord(
                        indicator_code=indicator_code,
                        subject_code=row.bank_code,
                        subject_label=row.bank_label,
                        period_end=period_end,
                        indicator_value=None if disputed else value,
                        unit_code="percent",
                        verification_status="not_verified" if disputed else month.status,
                        status_reason="official files disagree" if disputed else None,
                        category=None if disputed else row.category,
                        sources=sources,
                    )
                )
    return tuple(records)


def sofipo_series_records(
    result: SofipoSeriesResult,
    *,
    source_file: str | None = None,
    source_sha256: str | None = None,
) -> tuple[IndicatorRecord, ...]:
    """Convert verified SOFIPO history values into MXN indicators."""
    file_name = result.source_file if source_file is None else source_file
    sha256 = result.source_sha256 if source_sha256 is None else source_sha256
    return tuple(
        IndicatorRecord(
            indicator_code=f"sofipo_{item.concept}",
            subject_code=item.company_code,
            subject_label=item.company_name,
            period_end=_month_end(item.period),
            indicator_value=item.value,
            unit_code="MXN",
            verification_status="verified",
            status_reason=None,
            category=None,
            sources=(
                IndicatorSource(
                    file_name=file_name,
                    sha256=sha256,
                    locator=str(item.locator),
                ),
            ),
        )
        for item in result.values
    )


def sofipo_capital_records(
    result: SofipoCapitalResult,
    *,
    source_file: str | None = None,
    source_sha256: str | None = None,
) -> tuple[IndicatorRecord, ...]:
    """Convert SOFIPO NICAP rows into NICAP and capital amount indicators."""
    file_name = result.source_file if source_file is None else source_file
    sha256 = result.source_sha256 if source_sha256 is None else source_sha256
    period_end = _month_end(result.period)
    records: list[IndicatorRecord] = []
    for row in result.rows:
        sources = (
            IndicatorSource(
                file_name=file_name,
                sha256=sha256,
                locator=str(row.locator),
            ),
        )
        for indicator_code, unit_code, value in (
            ("sofipo_nicap", "percent", row.nicap_percent),
            ("sofipo_net_capital", "MXN", row.net_capital),
            ("sofipo_capital_requirement", "MXN", row.requirement),
        ):
            records.append(
                IndicatorRecord(
                    indicator_code=indicator_code,
                    subject_code=row.code,
                    subject_label=row.printed_name,
                    period_end=period_end,
                    indicator_value=value,
                    unit_code=unit_code,
                    verification_status=row.status,
                    status_reason=row.reason,
                    category=row.category,
                    sources=sources,
                )
            )
    return tuple(records)


def banxico_records(
    response: SieResponse,
    *,
    source_file: str | None = None,
    source_sha256: str | None = None,
) -> tuple[IndicatorRecord, ...]:
    """Convert Banxico series observations into official indicators."""
    file_name = response.source_file if source_file is None else source_file
    sha256 = response.source_sha256 if source_sha256 is None else source_sha256
    records: list[IndicatorRecord] = []
    for series_code, indicator_code, unit_code in (
        ("cetes_28", "cetes_28d", "percent"),
        ("udi", "udi", "MXN_per_UDI"),
        ("inpc", "inpc", "index"),
    ):
        series = response.by_code(series_code)
        for observation in series.observations:
            if observation.value is None:
                continue
            # Banxico dates a month by its first day. The other monthly indicators use the last.
            period_end = (
                _last_day(observation.date) if series_code == "inpc" else observation.date
            )
            records.append(
                IndicatorRecord(
                    indicator_code=indicator_code,
                    subject_code="mexico",
                    subject_label=_MEXICO_LABEL,
                    period_end=period_end,
                    indicator_value=observation.value,
                    unit_code=unit_code,
                    verification_status="reported",
                    status_reason=None,
                    category=None,
                    sources=(
                        IndicatorSource(
                            file_name=file_name,
                            sha256=sha256,
                            locator=observation.date.isoformat(),
                        ),
                    ),
                )
            )
    for item in annual_inflation(response.by_code("inpc")):
        base_date = item.date.replace(year=item.date.year - 1)
        records.append(
            IndicatorRecord(
                indicator_code="annual_inflation",
                subject_code="mexico",
                subject_label=_MEXICO_LABEL,
                period_end=_last_day(item.date),
                # The reader gives a ratio (0.0825); scaleb is exact.
                indicator_value=item.value.scaleb(2),
                unit_code="percent",
                verification_status="calculated",
                status_reason=None,
                category=None,
                sources=(
                    IndicatorSource(
                        file_name=file_name,
                        sha256=sha256,
                        locator=f"{item.date.isoformat()}; base {base_date.isoformat()}",
                    ),
                ),
            )
        )
    return tuple(records)


def _require_idle(connection: DatabaseConnection, action: str) -> None:
    if connection.info.transaction_status != pq.TransactionStatus.IDLE:
        raise OfficialIndicatorsError(f"{action} needs a connection without an open transaction")


def _record_label(record: IndicatorRecord) -> str:
    return f"{record.indicator_code}/{record.subject_code}/{record.period_end.isoformat()}"


def load_official_indicators(
    connection: DatabaseConnection,
    records: Iterable[IndicatorRecord],
    git_sha: str,
    *,
    accept_missing: bool = False,
) -> LoadReport:
    """Append new revisions for changed official indicators. Never deletes.

    A record without a value stops the load when a value is stored, unless accept_missing says
    that a person reviewed it. ``absent`` counts stored values that the input does not
    have, between its first and last period of each indicator; they stay as they are.
    """
    items = tuple(records)
    seen: set[tuple[str, str, date]] = set()
    for record in items:
        if not record.subject_code.strip():
            raise OfficialIndicatorsError(
                f"a row has no recognized code: {record.sources[0].file_name}, "
                f"locator {record.sources[0].locator}"
            )
        key = (record.indicator_code, record.subject_code, record.period_end)
        if key in seen:
            raise OfficialIndicatorsError(f"duplicate indicator key: {_record_label(record)}")
        seen.add(key)
    if not items:
        return LoadReport(inserted=0, revised=0, unchanged=0)
    _require_idle(connection, "loading")
    try:
        with connection.transaction():
            connection.execute("set transaction isolation level read committed")
            connection.execute("set local role service_role")
            connection.execute(
                "select pg_advisory_xact_lock(hashtextextended('mbm.official_indicators', 0))"
            )
            connection.execute(
                "create temp table official_indicator_input ("
                "ordinal bigint primary key, "
                "indicator_code text not null, "
                "subject_code text not null, "
                "subject_label text not null, "
                "period_end date not null, "
                "indicator_value numeric, "
                "unit_code text not null, "
                "verification_status text not null, "
                "status_reason text, "
                "category text, "
                "sources jsonb not null"
                ") on commit drop"
            )
            with connection.cursor() as cursor:
                cursor.executemany(
                    "insert into official_indicator_input ("
                    "ordinal, indicator_code, subject_code, subject_label, period_end, "
                    "indicator_value, unit_code, verification_status, status_reason, "
                    "category, sources"
                    ") values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    [
                        (
                            index,
                            record.indicator_code,
                            record.subject_code,
                            record.subject_label,
                            record.period_end,
                            record.indicator_value,
                            record.unit_code,
                            record.verification_status,
                            record.status_reason,
                            record.category,
                            Jsonb(
                                [
                                    {
                                        "file_name": item.file_name,
                                        "sha256": item.sha256,
                                        "locator": item.locator,
                                    }
                                    for item in record.sources
                                ]
                            ),
                        )
                        for index, record in enumerate(items)
                    ],
                )
            missing_rows = connection.execute(
                "with input_keys as ("
                "select distinct indicator_code, subject_code, period_end "
                "from official_indicator_input"
                "), latest as ("
                "select distinct on (v.indicator_code, v.subject_code, v.period_end) "
                "v.indicator_code, v.subject_code, v.period_end, v.indicator_value "
                "from reported.official_indicator_values v "
                "join input_keys k on k.indicator_code = v.indicator_code "
                "and k.subject_code = v.subject_code and k.period_end = v.period_end "
                "order by v.indicator_code, v.subject_code, v.period_end, v.revision desc"
                ") "
                "select i.indicator_code, i.subject_code, i.period_end::text "
                "from official_indicator_input i "
                "join latest l on l.indicator_code = i.indicator_code "
                "and l.subject_code = i.subject_code and l.period_end = i.period_end "
                "where i.indicator_value is null and l.indicator_value is not null "
                "order by i.ordinal"
            ).fetchall()
            if missing_rows and not accept_missing:
                shown = ", ".join("/".join(map(str, row)) for row in missing_rows)
                raise OfficialIndicatorsError(
                    f"missing value cannot replace a stored value ({len(missing_rows)}): {shown}"
                )
            downgrade = connection.execute(
                "with input_keys as ("
                "select distinct indicator_code, subject_code, period_end "
                "from official_indicator_input"
                "), latest as ("
                "select distinct on (v.indicator_code, v.subject_code, v.period_end) "
                "v.indicator_code, v.subject_code, v.period_end, v.indicator_value, "
                "v.verification_status "
                "from reported.official_indicator_values v "
                "join input_keys k on k.indicator_code = v.indicator_code "
                "and k.subject_code = v.subject_code and k.period_end = v.period_end "
                "order by v.indicator_code, v.subject_code, v.period_end, v.revision desc"
                ") "
                "select i.indicator_code, i.subject_code, i.period_end::text "
                "from official_indicator_input i "
                "join latest l on l.indicator_code = i.indicator_code "
                "and l.subject_code = i.subject_code and l.period_end = i.period_end "
                "where i.verification_status = 'single_file' "
                "and l.verification_status = 'verified_two_files' "
                "and (i.indicator_value is null or l.indicator_value is null "
                "or abs(i.indicator_value - l.indicator_value) > 0.005) "
                "order by i.ordinal limit 1"
            ).fetchone()
            if downgrade is not None:
                raise OfficialIndicatorsError(
                    "single-file value differs from the stored two-file value for "
                    f"{downgrade[0]}/{downgrade[1]}/{downgrade[2]}; "
                    "load both files"
                )
            row = connection.execute(
                "with input_keys as ("
                "select distinct indicator_code, subject_code, period_end "
                "from official_indicator_input"
                "), latest as ("
                "select distinct on (v.indicator_code, v.subject_code, v.period_end) "
                "v.indicator_code, v.subject_code, v.period_end, v.revision, "
                "v.indicator_value, v.unit_code, v.verification_status, v.category, "
                "v.status_reason "
                "from reported.official_indicator_values v "
                "join input_keys k on k.indicator_code = v.indicator_code "
                "and k.subject_code = v.subject_code and k.period_end = v.period_end "
                "order by v.indicator_code, v.subject_code, v.period_end, v.revision desc"
                "), classified as ("
                "select i.*, case when l.revision is null then 1 else l.revision + 1 end "
                "as new_revision "
                "from official_indicator_input i "
                "left join latest l on l.indicator_code = i.indicator_code "
                "and l.subject_code = i.subject_code and l.period_end = i.period_end "
                "where l.revision is null or ("
                "not (i.verification_status = 'single_file' "
                "and l.verification_status = 'verified_two_files' "
                "and i.indicator_value is not null and l.indicator_value is not null "
                "and abs(i.indicator_value - l.indicator_value) <= 0.005) "
                "and (i.indicator_value, i.unit_code, i.verification_status, i.category, "
                "i.status_reason) is distinct from (l.indicator_value, l.unit_code, "
                "l.verification_status, l.category, l.status_reason))"
                "), inserted as ("
                "insert into reported.official_indicator_values ("
                "indicator_code, subject_code, subject_label, period_end, revision, "
                "indicator_value, unit_code, verification_status, status_reason, category, "
                "sources, git_sha"
                ") select indicator_code, subject_code, subject_label, period_end, new_revision, "
                "indicator_value, unit_code, verification_status, status_reason, category, "
                "sources, %s from classified returning revision"
                ") select count(*) filter (where revision = 1), "
                "count(*) filter (where revision > 1) from inserted",
                (git_sha,),
            ).fetchone()
            assert (
                row is not None
                and type(row[0]) is int
                and type(row[1]) is int
            )
            inserted = row[0]
            revised = row[1]
            absent_row = connection.execute(
                "select count(*) from (select distinct v.indicator_code, v.subject_code, "
                "v.period_end from reported.official_indicator_values v "
                "join (select indicator_code, min(period_end) as first_end, "
                "max(period_end) as last_end from official_indicator_input "
                "group by indicator_code) p on p.indicator_code = v.indicator_code "
                "and v.period_end between p.first_end and p.last_end "
                "where not exists (select 1 from official_indicator_input i "
                "where i.indicator_code = v.indicator_code and i.subject_code = v.subject_code "
                "and i.period_end = v.period_end)) absent"
            ).fetchone()
            assert absent_row is not None and type(absent_row[0]) is int
            return LoadReport(
                inserted, revised, len(items) - inserted - revised, absent_row[0]
            )
    except psycopg.Error as error:
        raise OfficialIndicatorsError(
            f"database failure while loading official indicators "
            f"(SQLSTATE {error.sqlstate or 'none'})"
        ) from None


def publish_official_indicators(connection: DatabaseConnection) -> PublicationReport:
    """Make public.official_indicators_v1 equal to the latest stored revisions."""
    _require_idle(connection, "publishing")
    latest = (
        "with latest as materialized ("
        "select distinct on (indicator_code, subject_code, period_end) "
        f"{_PUBLIC_COLUMNS} "
        "from reported.official_indicator_values "
        "order by indicator_code, subject_code, period_end, revision desc"
        ") "
    )
    try:
        with connection.transaction():
            connection.execute("set transaction isolation level read committed")
            connection.execute("set local role service_role")
            connection.execute(
                "select pg_advisory_xact_lock(hashtextextended('mbm.official_indicators', 0))"
            )
            removed = connection.execute(
                latest
                + "delete from public.official_indicators_v1 published "
                "where not exists (select 1 from latest "
                "where latest.indicator_code = published.indicator_code "
                "and latest.subject_code = published.subject_code "
                "and latest.period_end = published.period_end "
                "and to_jsonb(latest) = to_jsonb(published) - 'published_at')"
            ).rowcount
            inserted = connection.execute(
                latest
                + f"insert into public.official_indicators_v1 ({_PUBLIC_COLUMNS}) "
                f"select {_PUBLIC_COLUMNS} from latest "
                "where not exists (select 1 from public.official_indicators_v1 published "
                "where published.indicator_code = latest.indicator_code "
                "and published.subject_code = latest.subject_code "
                "and published.period_end = latest.period_end)"
            ).rowcount
            row = connection.execute(
                "select count(*) from public.official_indicators_v1"
            ).fetchone()
            assert row is not None and type(row[0]) is int
            return PublicationReport(inserted, removed, row[0] - inserted)
    except psycopg.Error as error:
        raise OfficialIndicatorsError(
            f"database failure during publication (SQLSTATE {error.sqlstate or 'none'})"
        ) from None
