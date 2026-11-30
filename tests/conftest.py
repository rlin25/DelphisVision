"""Shared fixtures. Database tests use a real Postgres from DATABASE_URL (``make test`` provides
one in a throwaway Compose project); each test gets its own freshly created database."""

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from config_values import CONTRACT, ENV
from psycopg.conninfo import make_conninfo


@pytest.fixture
def config_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment the app needs to start: the real contract config and its variables."""
    for name, value in {**ENV, "DV_CONFIG_PATH": str(CONTRACT)}.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def db_url() -> Iterator[str]:
    base = os.environ.get("DATABASE_URL")
    if not base:
        pytest.skip("DATABASE_URL not set; run `make test` for database tests")
    name = f"t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield make_conninfo(base, dbname=name)
    finally:
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def conn(db_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(db_url) as c:
        yield c
