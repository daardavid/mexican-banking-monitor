"""Disposable PostgreSQL databases for integration tests.

Tests that use ``migrated_database_url`` run only when ``MBM_TEST_DATABASE_ADMIN_URL``
names a local server. Each test gets its own database built from the repository
migrations, and the database is dropped afterwards.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

ADMIN_URL_VARIABLE = "MBM_TEST_DATABASE_ADMIN_URL"
_MIGRATIONS = Path(__file__).resolve().parents[1] / "supabase" / "migrations"
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _database_url(admin_url: str, name: str) -> str:
    return make_conninfo(admin_url, dbname=name)


def _drop(admin_url: str, name: str) -> None:
    with psycopg.connect(admin_url, autocommit=True) as connection:
        connection.execute(
            sql.SQL("drop database if exists {} with (force)").format(sql.Identifier(name))
        )


@pytest.fixture(scope="session")
def _migrated_template() -> Iterator[tuple[str, str]]:
    admin_url = os.environ.get(ADMIN_URL_VARIABLE)
    if not admin_url:
        pytest.skip(f"{ADMIN_URL_VARIABLE} is not set")
    if conninfo_to_dict(admin_url).get("host") not in _LOCAL_HOSTS:
        pytest.fail(f"{ADMIN_URL_VARIABLE} must name a local server")
    template = f"mbm_test_template_{uuid.uuid4().hex}"
    with psycopg.connect(admin_url, autocommit=True) as connection:
        for role in ("anon", "authenticated", "service_role"):
            exists = connection.execute(
                "select 1 from pg_roles where rolname = %s", (role,)
            ).fetchone()
            if exists is None:
                connection.execute(sql.SQL("create role {} nologin").format(sql.Identifier(role)))
        if _is_superuser(connection):
            # Supabase gives service_role BYPASSRLS; a plain server needs it stated.
            connection.execute("alter role service_role bypassrls")
        connection.execute(
            sql.SQL("create database {} template template0").format(sql.Identifier(template))
        )
    try:
        with psycopg.connect(_database_url(admin_url, template), autocommit=True) as connection:
            connection.execute("create schema extensions")
            connection.execute("grant usage on schema extensions to public")
            for migration in sorted(_MIGRATIONS.glob("*.sql")):
                connection.execute(migration.read_text(encoding="utf-8").encode("utf-8"))
        yield admin_url, template
    finally:
        _drop(admin_url, template)


def _is_superuser(connection: psycopg.Connection[tuple[object, ...]]) -> bool:
    row = connection.execute(
        "select rolsuper from pg_roles where rolname = current_user"
    ).fetchone()
    return row is not None and row[0] is True


@pytest.fixture
def migrated_database_url(_migrated_template: tuple[str, str]) -> Iterator[str]:
    """Connection string of a new, empty, fully migrated local database."""
    admin_url, template = _migrated_template
    name = f"mbm_test_{uuid.uuid4().hex}"
    with psycopg.connect(admin_url, autocommit=True) as connection:
        connection.execute(
            sql.SQL("create database {} template {}").format(
                sql.Identifier(name), sql.Identifier(template)
            )
        )
    try:
        yield _database_url(admin_url, name)
    finally:
        _drop(admin_url, name)
