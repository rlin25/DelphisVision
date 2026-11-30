"""Fixtures for the drift suite. The SQL checks need a real Postgres (AGENTS.md)."""

import os
import uuid
from collections.abc import Callable, Iterator

import psycopg
import pytest
from psycopg import conninfo, sql


@pytest.fixture(scope="session")
def fresh_database() -> Iterator[Callable[[], str]]:
    """Factory for empty databases on the DATABASE_URL server, all dropped at session end.

    Session-scoped (unlike the per-test ``db_url``) so the contract schema is built once.
    """
    admin_url = os.environ.get("DATABASE_URL")
    if not admin_url:
        pytest.skip("DATABASE_URL not set; run `make test` for database tests")
    created: list[str] = []

    def make() -> str:
        name = f"drift_{uuid.uuid4().hex[:12]}"
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        created.append(name)
        return conninfo.make_conninfo(admin_url, dbname=name)

    yield make
    with psycopg.connect(admin_url, autocommit=True) as conn:
        for name in created:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )
