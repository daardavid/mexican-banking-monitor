from __future__ import annotations

import contextlib

import pytest
from pydantic import SecretStr
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.ingestion.cnbv_portfolio import ObservationOutcome
from mx_bank_monitor.ingestion.discovery import ArtifactRetrievalError
from mx_bank_monitor.persistence.postgres import DatabaseConnectionError
from mx_bank_monitor.settings import Settings

SECRET_MARKER = "THIS_PASSWORD_MUST_NEVER_APPEAR"
DATABASE_URL = f"postgresql://monitor:{SECRET_MARKER}@database.invalid:6543/postgres"
runner = CliRunner()


def test_doctor_database_rejects_missing_configuration(monkeypatch) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))

    result = runner.invoke(cli.app, ["doctor", "--database"])

    assert result.exit_code != 0
    assert "MBM_DATABASE_URL is not configured" in result.output


def test_doctor_database_runs_ping_and_schema_preflight(monkeypatch) -> None:
    calls: list[str] = []

    class PassingRepository:
        def __init__(self, database_url: SecretStr) -> None:
            assert database_url.get_secret_value() == DATABASE_URL

        def ping(self) -> bool:
            calls.append("ping")
            return True

        def preflight_schema(self) -> None:
            calls.append("schema")

    settings = Settings(_env_file=None, database_url=DATABASE_URL)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "PostgresRepository", PassingRepository)

    result = runner.invoke(cli.app, ["doctor", "--database"])

    assert result.exit_code == 0
    assert calls == ["ping", "schema"]
    assert "database reachable: yes" in result.output
    assert "database schema: expected legacy objects present" in result.output
    assert SECRET_MARKER not in result.output
    assert DATABASE_URL not in result.output


def test_doctor_database_connection_failure_is_secret_safe(monkeypatch) -> None:
    class FailingRepository:
        def __init__(self, _database_url: SecretStr) -> None:
            pass

        def ping(self) -> bool:
            raise DatabaseConnectionError(
                "Database preflight could not connect; check configuration and network access."
            )

        def preflight_schema(self) -> None:
            raise AssertionError("schema preflight must not run after a failed ping")

    settings = Settings(_env_file=None, database_url=DATABASE_URL)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "PostgresRepository", FailingRepository)

    result = runner.invoke(cli.app, ["doctor", "--database"])

    assert result.exit_code == 1
    assert "database preflight failed" in result.output
    assert SECRET_MARKER not in result.output
    assert DATABASE_URL not in result.output


@pytest.mark.parametrize(
    "arguments",
    [
        ["publish-definitions"],
        ["ingest-cnbv-slice", "--store", "local"],
        ["review-fact", "1", "ACCEPT", "--actor", "reviewer", "--reason", "Checked."],
    ],
)
def test_writing_commands_reject_missing_database(monkeypatch, arguments: list[str]) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))

    result = runner.invoke(cli.app, arguments)

    assert result.exit_code != 0
    assert "MBM_DATABASE_URL is not configured" in result.output


def test_ingestion_refuses_laptop_only_evidence_for_a_shared_database(monkeypatch) -> None:
    def no_network(*_: object, **__: object) -> None:
        raise AssertionError("the refusal must come before any retrieval")

    settings = Settings(_env_file=None, database_url=DATABASE_URL)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "resolve_git_sha", lambda _root: "a" * 40)
    monkeypatch.setattr(cli, "HttpArtifactClient", no_network)

    result = runner.invoke(cli.app, ["ingest-cnbv-slice", "--store", "local"])

    assert result.exit_code != 0
    assert "requires a local database" in result.output
    assert SECRET_MARKER not in result.output


def test_publishing_stops_when_the_commit_is_not_reviewed(monkeypatch) -> None:
    def dirty(_root: object) -> str:
        raise cli.ProvenanceError("reviewed files have uncommitted changes")

    settings = Settings(_env_file=None, database_url=DATABASE_URL)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "resolve_git_sha", dirty)

    result = runner.invoke(cli.app, ["publish-definitions"])

    assert result.exit_code == 1
    assert "uncommitted changes" in result.output


@pytest.mark.parametrize(
    ("database_url", "message"),
    [
        (f"host=localhost hostaddr=203.0.113.5 password={SECRET_MARKER}", "requires a local"),
        (f"host=localhost {SECRET_MARKER}", "not a valid connection string"),
    ],
)
def test_local_store_checks_the_real_target(monkeypatch, database_url: str, message: str) -> None:
    settings = Settings(_env_file=None, database_url=database_url)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "resolve_git_sha", lambda _config_dir: "a" * 40)

    result = runner.invoke(cli.app, ["ingest-cnbv-slice", "--store", "local"])

    assert result.exit_code != 0
    assert message in result.output
    assert SECRET_MARKER not in result.output


def test_network_failure_without_a_response_still_reaches_the_audit(monkeypatch) -> None:
    class Client:
        def __init__(self, **_: object) -> None: ...

        def __enter__(self) -> Client:
            return self

        def __exit__(self, *_: object) -> None: ...

        def retrieve(self, *_: object, **__: object) -> None:
            raise ArtifactRetrievalError("The source could not be reached.")

    class Repository:
        def __init__(self, _database_url: object) -> None: ...

        def connection(self) -> contextlib.AbstractContextManager[None]:
            return contextlib.nullcontext()

    received = []

    def ingest(_connection: object, outcome: ObservationOutcome, *_: object, **__: object) -> None:
        received.append(outcome.failure)
        raise cli.RegulatorySliceError("observation_failed", "The source could not be reached.")

    settings = Settings(_env_file=None, database_url="host=127.0.0.1 dbname=unused")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "resolve_git_sha", lambda _config_dir: "a" * 40)
    monkeypatch.setattr(cli, "HttpArtifactClient", Client)
    monkeypatch.setattr(cli, "PostgresRepository", Repository)
    monkeypatch.setattr(cli, "ingest_regulatory_slice", ingest)

    result = runner.invoke(cli.app, ["ingest-cnbv-slice", "--store", "local"])

    assert result.exit_code == 1
    assert received[0] is not None
    assert "slice ingestion failed" in result.output
