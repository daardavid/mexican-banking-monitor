"""Integration and CLI tests for undoing one CNBV load with human REVOKE decisions."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import psycopg
import pytest
from conftest import FIRST_REVIEWED_INSTITUTIONS
from test_backfill import _synthetic_concept_catalog_csv, _synthetic_historical_csv
from test_metric_engine import _calculate
from test_phase7_scenarios import _head_decision_id
from test_regulatory_slice import (
    GIT_SHA,
    _build_outcome,
    _bundle_and_source,
    _publish,
    _rows,
    _scalar,
)
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.persistence.backfill import run_backfill
from mx_bank_monitor.persistence.public_metrics import publish_bank_metrics
from mx_bank_monitor.persistence.regulatory_slice import record_human_decision
from mx_bank_monitor.persistence.undo_load import (
    LoadSelection,
    LoadSummary,
    UndoLoadError,
    UndoReport,
    inspect_load,
    undo_load,
)
from mx_bank_monitor.settings import Settings

pytestmark = pytest.mark.usefixtures("first_reviewed_banks")

runner = CliRunner()
TWO_MONTHS = ("202603", "202604")
OTHER_TWO_MONTHS = ("202605", "202606")
ALL_FOUR_MONTHS = TWO_MONTHS + OTHER_TWO_MONTHS
TWO_MONTH_FACTS = 2 * len(FIRST_REVIEWED_INSTITUTIONS) * 7 * 2


def _db_now(database_url: str) -> datetime:
    value = _scalar(database_url, "select clock_timestamp()")
    assert isinstance(value, datetime)
    return value


def _fact_ids(database_url: str) -> list[int]:
    rows = _rows(
        database_url,
        "select reported_fact_id from reported.reported_facts order by reported_fact_id",
    )
    ids = [row[0] for row in rows]
    assert all(type(item) is int for item in ids)
    return [int(item) for item in ids]


def _expected_hash(ids: list[int]) -> str:
    return sha256("\n".join(str(item) for item in sorted(ids)).encode("ascii")).hexdigest()


def _publish_metrics(database_url: str) -> None:
    metric = _bundle_and_source()[0].metrics.metrics[0]
    _calculate(database_url, metric)
    with psycopg.connect(database_url) as connection:
        publish_bank_metrics(connection)


def _load_two_months(
    database_url: str,
    tmp_path: Path,
    periods: tuple[str, ...],
    *,
    git_sha: str = GIT_SHA,
) -> LoadSelection:
    before = _db_now(database_url)
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(
        source,
        historical_csv=_synthetic_historical_csv(periods),
        concept_csv=_synthetic_concept_catalog_csv(),
    )
    with psycopg.connect(database_url) as connection:
        _publish(connection, bundle)
        run_backfill(
            connection,
            outcome,
            LocalArtifactStore(tmp_path),
            source=source,
            git_sha=git_sha,
            periods=periods,
        )
    after = _db_now(database_url)
    return LoadSelection("cnbv_portfolio", git_sha, before, after)


def _run_two_loads(
    database_url: str, tmp_path: Path
) -> tuple[LoadSelection, LoadSelection]:
    before_first = _db_now(database_url)
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(
        source,
        historical_csv=_synthetic_historical_csv(ALL_FOUR_MONTHS),
        concept_csv=_synthetic_concept_catalog_csv(),
    )
    with psycopg.connect(database_url) as connection:
        _publish(connection, bundle)
        run_backfill(
            connection,
            outcome,
            LocalArtifactStore(tmp_path),
            source=source,
            git_sha=GIT_SHA,
            periods=TWO_MONTHS,
        )
    boundary = _db_now(database_url)
    with psycopg.connect(database_url) as connection:
        run_backfill(
            connection,
            outcome,
            LocalArtifactStore(tmp_path),
            source=source,
            git_sha=GIT_SHA,
            periods=OTHER_TWO_MONTHS,
        )
    after_second = _db_now(database_url)
    return (
        LoadSelection("cnbv_portfolio", GIT_SHA, before_first, boundary),
        LoadSelection("cnbv_portfolio", GIT_SHA, boundary, after_second),
    )


def _head_rows(database_url: str, fact_ids: list[int]) -> list[tuple[str, str | None]]:
    rows = _rows(
        database_url,
        """
        select effective.decision, head.actor_kind
        from audit.effective_review_decisions as effective
        join audit.review_decisions as head
          on head.review_decision_id = effective.review_decision_id
        where effective.reported_fact_id = any(%s::bigint[])
        order by effective.reported_fact_id
        """,
        (fact_ids,),
    )
    return [(str(row[0]), None if row[1] is None else str(row[1])) for row in rows]


def test_load_selection_validates_the_window_and_git_sha() -> None:
    now = datetime.now(UTC)
    until = now - timedelta(minutes=1)
    valid = LoadSelection("cnbv_portfolio", GIT_SHA, until - timedelta(hours=1), until)
    assert valid.git_sha == GIT_SHA

    with pytest.raises(ValueError, match="git_sha"):
        LoadSelection("cnbv_portfolio", "A" * 40, until - timedelta(hours=1), until)
    with pytest.raises(ValueError, match="git_sha"):
        LoadSelection("cnbv_portfolio", "a" * 39, until - timedelta(hours=1), until)
    naive = datetime.now()
    with pytest.raises(ValueError, match="timezone-aware"):
        LoadSelection("cnbv_portfolio", GIT_SHA, naive - timedelta(hours=1), naive)
    with pytest.raises(ValueError, match="since must be before"):
        LoadSelection("cnbv_portfolio", GIT_SHA, until, until - timedelta(hours=1))
    with pytest.raises(ValueError, match="24 hours"):
        LoadSelection(
            "cnbv_portfolio",
            GIT_SHA,
            until - timedelta(hours=24, seconds=1),
            until,
        )
    LoadSelection("cnbv_portfolio", GIT_SHA, until - timedelta(hours=24), until)


def test_inspect_load_summary_is_read_only_and_hashes_the_sorted_fact_ids(
    migrated_database_url: str, tmp_path: Path
) -> None:
    selection = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    _publish_metrics(migrated_database_url)
    ids = _fact_ids(migrated_database_url)
    assert len(ids) == TWO_MONTH_FACTS
    before = {
        table: _scalar(migrated_database_url, f"select count(*) from {table}")
        for table in (
            "reported.reported_facts",
            "audit.review_decisions",
            "public.regulatory_bank_metrics_v1",
        )
    }

    with psycopg.connect(migrated_database_url) as connection:
        summary = inspect_load(connection, selection)

    assert isinstance(summary, LoadSummary)
    assert summary.runs == 3
    assert summary.first_run_started_at <= summary.last_run_started_at
    assert summary.facts == TWO_MONTH_FACTS
    assert summary.accepted_by_system == TWO_MONTH_FACTS
    assert summary.accepted_by_person == 0
    assert summary.already_revoked == 0
    assert summary.other == 0
    assert summary.fact_ids_sha256 == _expected_hash(ids)
    assert summary.public_rows_affected == summary.public_rows_total > 0
    assert {
        table: _scalar(migrated_database_url, f"select count(*) from {table}")
        for table in before
    } == before


def test_wrong_fact_count_or_hash_refuses_and_changes_nothing(
    migrated_database_url: str, tmp_path: Path
) -> None:
    selection = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    with psycopg.connect(migrated_database_url) as connection:
        summary = inspect_load(connection, selection)
    decisions_before = _scalar(migrated_database_url, "select count(*) from audit.review_decisions")

    for expected_facts, expected_sha in (
        (summary.facts + 1, summary.fact_ids_sha256),
        (summary.facts, "0" * 64),
    ):
        with (
            psycopg.connect(migrated_database_url) as connection,
            pytest.raises(UndoLoadError, match="does not match"),
        ):
            undo_load(
                connection,
                selection,
                expected_facts=expected_facts,
                expected_sha256=expected_sha,
                actor_key="analyst_one",
                reason="Wrong expectation.",
            )

    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == (
        decisions_before
    )
    assert _head_rows(migrated_database_url, _fact_ids(migrated_database_url)) == [
        ("ACCEPT", "SYSTEM_POLICY")
    ] * TWO_MONTH_FACTS


@pytest.mark.parametrize("batch_size", [0, 2001])
def test_batch_size_must_be_between_one_and_two_thousand(
    migrated_database_url: str, tmp_path: Path, batch_size: int
) -> None:
    selection = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    with psycopg.connect(migrated_database_url) as connection:
        summary = inspect_load(connection, selection)
        with pytest.raises(UndoLoadError, match="batch_size"):
            undo_load(
                connection,
                selection,
                expected_facts=summary.facts,
                expected_sha256=summary.fact_ids_sha256,
                actor_key="analyst_one",
                reason="Checking batch size.",
                batch_size=batch_size,
            )


def test_undo_one_load_keeps_the_other_load_and_removes_only_its_public_rows(
    migrated_database_url: str, tmp_path: Path
) -> None:
    earlier, _later = _run_two_loads(migrated_database_url, tmp_path)
    _publish_metrics(migrated_database_url)
    earlier_ids = [
        int(row[0])
        for row in _rows(
            migrated_database_url,
            "select reported_fact_id from reported.reported_facts "
            "where period_end <= date '2026-04-30' order by reported_fact_id",
        )
    ]
    later_ids = [
        int(row[0])
        for row in _rows(
            migrated_database_url,
            "select reported_fact_id from reported.reported_facts "
            "where period_end >= date '2026-05-31' order by reported_fact_id",
        )
    ]
    assert len(earlier_ids) == len(later_ids) == TWO_MONTH_FACTS
    decisions_before = _scalar(migrated_database_url, "select count(*) from audit.review_decisions")
    facts_before = _scalar(migrated_database_url, "select count(*) from reported.reported_facts")
    public_before = _scalar(
        migrated_database_url, "select count(*) from public.regulatory_bank_metrics_v1"
    )

    with psycopg.connect(migrated_database_url) as connection:
        summary = inspect_load(connection, earlier)
        assert summary.facts == len(earlier_ids)
        report = undo_load(
            connection,
            earlier,
            expected_facts=summary.facts,
            expected_sha256=summary.fact_ids_sha256,
            actor_key="analyst_one",
            reason="Undo the earlier load.",
        )

    assert report.revoked == summary.accepted_by_system == len(earlier_ids)
    assert report.public_rows_affected > 0
    assert report.public_rows_remaining == public_before - summary.public_rows_affected
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == (
        facts_before
    )
    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == (
        decisions_before + len(earlier_ids)
    )
    assert _head_rows(migrated_database_url, earlier_ids) == [("REVOKE", "HUMAN")] * len(
        earlier_ids
    )
    assert _head_rows(migrated_database_url, later_ids) == [
        ("ACCEPT", "SYSTEM_POLICY")
    ] * len(later_ids)
    assert _rows(
        migrated_database_url,
        "select 1 from public.regulatory_bank_metrics_v1 where period_end <= date '2026-04-30'",
    ) == []
    assert _rows(
        migrated_database_url,
        "select 1 from public.regulatory_bank_metrics_v1 where period_end >= date '2026-05-31'",
    )
    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == (
        decisions_before + len(earlier_ids)
    )


def test_undo_leaves_person_accepted_facts_untouched(
    migrated_database_url: str, tmp_path: Path
) -> None:
    selection = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    ids = _fact_ids(migrated_database_url)
    person_fact = ids[0]
    head = _head_decision_id(migrated_database_url, person_fact)
    with psycopg.connect(migrated_database_url) as connection:
        revoke_id = record_human_decision(
            connection,
            reported_fact_id=person_fact,
            decision="REVOKE",
            actor_key="analyst_two",
            reason="Temporary hold.",
            expected_head_decision_id=head,
        )
        record_human_decision(
            connection,
            reported_fact_id=person_fact,
            decision="ACCEPT",
            actor_key="analyst_two",
            reason="Person accepted after review.",
            expected_head_decision_id=revoke_id,
        )
    decisions_for_person = _scalar(
        migrated_database_url,
        "select count(*) from audit.review_decisions where reported_fact_id = %s",
        (person_fact,),
    )

    with psycopg.connect(migrated_database_url) as connection:
        summary = inspect_load(connection, selection)
        assert summary.facts == len(ids)
        assert summary.accepted_by_person == 1
        assert summary.accepted_by_system == len(ids) - 1
        report = undo_load(
            connection,
            selection,
            expected_facts=summary.facts,
            expected_sha256=summary.fact_ids_sha256,
            actor_key="analyst_one",
            reason="Undo the automatic accepts.",
        )

    assert report.accepted_by_person == 1
    assert report.revoked == len(ids) - 1
    assert _head_rows(migrated_database_url, [person_fact]) == [("ACCEPT", "HUMAN")]
    assert _scalar(
        migrated_database_url,
        "select count(*) from audit.review_decisions where reported_fact_id = %s",
        (person_fact,),
    ) == decisions_for_person
    assert _head_rows(migrated_database_url, ids[1:]) == [("REVOKE", "HUMAN")] * (len(ids) - 1)


def test_small_batches_revoke_every_automatic_accept(
    migrated_database_url: str, tmp_path: Path
) -> None:
    selection = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    with psycopg.connect(migrated_database_url) as connection:
        summary = inspect_load(connection, selection)
        report = undo_load(
            connection,
            selection,
            expected_facts=summary.facts,
            expected_sha256=summary.fact_ids_sha256,
            actor_key="analyst_one",
            reason="Small batches.",
            batch_size=30,
        )

    assert report.revoked == TWO_MONTH_FACTS
    assert report.batches == 5
    assert _scalar(
        migrated_database_url,
        "select count(*) from audit.review_decisions "
        "where decision = 'REVOKE' and actor_kind = 'HUMAN'",
    ) == TWO_MONTH_FACTS


def test_interrupted_after_first_batch_repeats_and_a_second_run_revokes_zero(
    migrated_database_url: str, tmp_path: Path
) -> None:
    selection = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    ids = _fact_ids(migrated_database_url)
    assert len(ids) == TWO_MONTH_FACTS
    cutoff = ids[9]
    with psycopg.connect(migrated_database_url, autocommit=True) as admin:
        admin.execute(
            f"""
            create function public.test_fail_undo_batch()
            returns trigger
            language plpgsql
            as $$
            begin
                if new.human_actor_key = 'analyst_undo'
                    and new.decision = 'REVOKE'
                    and new.reported_fact_id > {cutoff}
                then
                    raise exception 'simulated failure after first batch';
                end if;
                return new;
            end;
            $$
            """
        )
        admin.execute(
            """
            create trigger test_fail_undo_batch
            before insert on audit.review_decisions
            for each row execute function public.test_fail_undo_batch()
            """
        )
    try:
        with psycopg.connect(migrated_database_url) as connection:
            summary = inspect_load(connection, selection)
            with pytest.raises(UndoLoadError) as raised:
                undo_load(
                    connection,
                    selection,
                    expected_facts=summary.facts,
                    expected_sha256=summary.fact_ids_sha256,
                    actor_key="analyst_undo",
                    reason="Interrupted undo.",
                    batch_size=10,
                )
        assert "10" in str(raised.value)
        assert "repeat" in str(raised.value)
        assert _scalar(
            migrated_database_url,
            "select count(*) from audit.review_decisions where human_actor_key = 'analyst_undo'",
        ) == 10
    finally:
        with psycopg.connect(migrated_database_url, autocommit=True) as admin:
            admin.execute("drop trigger if exists test_fail_undo_batch on audit.review_decisions")
            admin.execute("drop function if exists public.test_fail_undo_batch()")

    with psycopg.connect(migrated_database_url) as connection:
        summary = inspect_load(connection, selection)
        assert summary.facts == TWO_MONTH_FACTS
        assert summary.fact_ids_sha256 == _expected_hash(ids)
        report = undo_load(
            connection,
            selection,
            expected_facts=summary.facts,
            expected_sha256=summary.fact_ids_sha256,
            actor_key="analyst_undo",
            reason="Interrupted undo.",
            batch_size=10,
        )
        assert report.already_revoked == 10
        assert report.revoked == TWO_MONTH_FACTS - 10

        again = undo_load(
            connection,
            selection,
            expected_facts=summary.facts,
            expected_sha256=summary.fact_ids_sha256,
            actor_key="analyst_undo",
            reason="Interrupted undo.",
            batch_size=10,
        )

    assert again.already_revoked == TWO_MONTH_FACTS
    assert again.revoked == 0
    assert _scalar(
        migrated_database_url,
        "select count(*) from audit.review_decisions where human_actor_key = 'analyst_undo'",
    ) == TWO_MONTH_FACTS


def _insert_run(
    database_url: str,
    *,
    trigger_kind: str,
    git_sha: str,
    status: str,
) -> None:
    with psycopg.connect(database_url) as connection:
        row = connection.execute(
            """
            insert into audit.ingestion_runs (
                source_id,
                source_definition_version,
                trigger_kind,
                status,
                parser_implementation_key,
                parser_implementation_version,
                identity_definition_hash,
                git_sha,
                parameters
            )
            select
                source_id,
                source_definition_version,
                %s,
                'pending',
                parser_implementation_key,
                parser_implementation_version,
                identity_definition_hash,
                %s,
                parameters
            from audit.ingestion_runs
            order by created_at desc
            limit 1
            returning ingestion_run_id
            """,
            (trigger_kind, git_sha),
        ).fetchone()
        assert row is not None
        connection.execute(
            "update audit.ingestion_runs set status = 'running' where ingestion_run_id = %s",
            (row[0],),
        )
        if status != "running":
            connection.execute(
                "update audit.ingestion_runs set status = %s where ingestion_run_id = %s",
                (status, row[0]),
            )


def test_inspect_refuses_when_no_run_started_in_the_window(
    migrated_database_url: str,
) -> None:
    now = datetime.now(UTC)
    selection = LoadSelection(
        "cnbv_portfolio",
        GIT_SHA,
        now - timedelta(hours=1),
        now - timedelta(minutes=1),
    )
    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(UndoLoadError, match="No ingestion run"),
    ):
        inspect_load(connection, selection)


def test_inspect_refuses_another_git_sha_in_the_window(
    migrated_database_url: str, tmp_path: Path
) -> None:
    before = _db_now(migrated_database_url)
    _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    _load_two_months(migrated_database_url, tmp_path, OTHER_TWO_MONTHS, git_sha="b" * 40)
    after = _db_now(migrated_database_url)
    selection = LoadSelection("cnbv_portfolio", GIT_SHA, before, after)
    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(UndoLoadError, match="git_sha"),
    ):
        inspect_load(connection, selection)


def test_inspect_refuses_a_running_run_in_the_window(
    migrated_database_url: str, tmp_path: Path
) -> None:
    selection = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    _insert_run(
        migrated_database_url,
        trigger_kind="backfill",
        git_sha=GIT_SHA,
        status="running",
    )
    wider = LoadSelection(
        "cnbv_portfolio", GIT_SHA, selection.since, _db_now(migrated_database_url)
    )
    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(UndoLoadError, match="running"),
    ):
        inspect_load(connection, wider)
    with psycopg.connect(migrated_database_url) as connection:
        summary = inspect_load(connection, replace(wider, include_unfinished=True))
    assert summary.runs == 4


def test_inspect_refuses_a_window_in_the_future(migrated_database_url: str) -> None:
    now = _db_now(migrated_database_url)
    selection = LoadSelection("cnbv_portfolio", GIT_SHA, now, now + timedelta(minutes=5))
    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(UndoLoadError, match="future"),
    ):
        inspect_load(connection, selection)


def test_inspect_refuses_a_non_backfill_run_in_the_window(
    migrated_database_url: str, tmp_path: Path
) -> None:
    selection = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    _insert_run(
        migrated_database_url,
        trigger_kind="manual",
        git_sha=GIT_SHA,
        status="succeeded",
    )
    wider = LoadSelection(
        "cnbv_portfolio", GIT_SHA, selection.since, _db_now(migrated_database_url)
    )
    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(UndoLoadError, match="backfill"),
    ):
        inspect_load(connection, wider)


def _cli_window() -> tuple[str, str]:
    until = datetime.now(UTC) - timedelta(minutes=1)
    since = until - timedelta(hours=1)
    return since.isoformat(), until.isoformat()


@pytest.mark.parametrize(
    "missing", ["--expect-facts", "--expect-sha256", "--actor", "--reason"]
)
def test_cli_undo_load_execute_requires_the_four_options(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    def must_not_run(*_: object, **__: object) -> object:
        raise AssertionError("validation must run before settings or database use")

    monkeypatch.setattr(cli, "get_settings", must_not_run)
    since, until = _cli_window()
    options = {
        "--expect-facts": "140",
        "--expect-sha256": "0" * 64,
        "--actor": "analyst_one",
        "--reason": "Approved undo.",
    }
    del options[missing]
    args = [
        "undo-load",
        "--source",
        "cnbv_portfolio",
        "--git-sha",
        GIT_SHA,
        "--since",
        since,
        "--until",
        until,
        "--execute",
    ]
    for flag, value in options.items():
        args.extend([flag, value])
    result = runner.invoke(cli.app, args)
    assert result.exit_code != 0
    assert "requires" in result.output


def test_cli_undo_load_dry_run_prints_summary_and_changes_nothing(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selection = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    _publish_metrics(migrated_database_url)
    with psycopg.connect(migrated_database_url) as connection:
        summary = inspect_load(connection, selection)
    decisions_before = _scalar(migrated_database_url, "select count(*) from audit.review_decisions")
    public_before = _scalar(
        migrated_database_url, "select count(*) from public.regulatory_bank_metrics_v1"
    )
    settings = Settings(_env_file=None, database_url=migrated_database_url)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    result = runner.invoke(
        cli.app,
        [
            "undo-load",
            "--source",
            "cnbv_portfolio",
            "--git-sha",
            GIT_SHA,
            "--since",
            selection.since.isoformat(),
            "--until",
            selection.until.isoformat(),
        ],
    )

    assert result.exit_code == 0
    assert f"runs: {summary.runs}" in result.output
    assert f"facts: {summary.facts}" in result.output
    assert f"accepted_by_system: {summary.accepted_by_system}" in result.output
    assert f"fact_ids_sha256: {summary.fact_ids_sha256}" in result.output
    assert "nothing was changed" in result.output
    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == (
        decisions_before
    )
    assert _scalar(
        migrated_database_url, "select count(*) from public.regulatory_bank_metrics_v1"
    ) == public_before


def test_cli_undo_load_execute_prints_report_and_remaining_public_rows(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selection = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    _publish_metrics(migrated_database_url)
    with psycopg.connect(migrated_database_url) as connection:
        summary = inspect_load(connection, selection)
    settings = Settings(_env_file=None, database_url=migrated_database_url)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    result = runner.invoke(
        cli.app,
        [
            "undo-load",
            "--source",
            "cnbv_portfolio",
            "--git-sha",
            GIT_SHA,
            "--since",
            selection.since.isoformat(),
            "--until",
            selection.until.isoformat(),
            "--execute",
            "--expect-facts",
            str(summary.facts),
            "--expect-sha256",
            summary.fact_ids_sha256,
            "--actor",
            "analyst_one",
            "--reason",
            "Undo one load.",
        ],
    )

    assert result.exit_code == 0
    assert f"revoked: {summary.accepted_by_system}" in result.output
    assert "public_rows_remaining:" in result.output
    assert f"public_rows_remaining: {summary.public_rows_total - summary.public_rows_affected}" in (
        result.output
    )
    assert _scalar(
        migrated_database_url,
        "select count(*) from audit.review_decisions where decision = 'REVOKE'",
    ) == summary.accepted_by_system


def test_window_must_hold_exactly_one_whole_load(
    migrated_database_url: str, tmp_path: Path
) -> None:
    first = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    second = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    with psycopg.connect(migrated_database_url, autocommit=True) as connection:
        starts = [
            row[0]
            for row in connection.execute(
                "select started_at from audit.ingestion_runs order by started_at limit 3"
            )
        ]
        with pytest.raises(UndoLoadError, match="exactly one load"):
            inspect_load(connection, replace(first, until=second.until))
        with pytest.raises(UndoLoadError, match="exactly one load"):
            inspect_load(connection, replace(first, since=starts[1]))
        with pytest.raises(UndoLoadError, match="leaves out some runs"):
            inspect_load(connection, replace(first, until=starts[2]))
        summary = inspect_load(connection, first)
    assert (summary.runs, summary.first_period, summary.last_period) == (3, *TWO_MONTHS)


def test_restore_accepts_again_only_the_facts_of_that_undo(
    migrated_database_url: str, tmp_path: Path
) -> None:
    selection = _load_two_months(migrated_database_url, tmp_path, TWO_MONTHS)
    with psycopg.connect(migrated_database_url) as connection:
        summary = inspect_load(connection, selection)

        def run(reason: str, restore_reason: str | None = None) -> UndoReport:
            return undo_load(
                connection,
                selection,
                expected_facts=summary.facts,
                expected_sha256=summary.fact_ids_sha256,
                actor_key="analyst_one",
                reason=reason,
                restore_reason=restore_reason,
            )

        assert run("Wrong file.").revoked == TWO_MONTH_FACTS
        with pytest.raises(UndoLoadError, match="that exact reason"):
            run("Nothing to restore.", "Another reason.")
        report = run("The file was right.", "Wrong file.")
        assert (report.revoked, report.restored) == (0, TWO_MONTH_FACTS)
        assert run("Again.", "Wrong file.").restored == 0
        after = inspect_load(connection, selection)
    assert (after.accepted_by_person, after.already_revoked) == (TWO_MONTH_FACTS, 0)
