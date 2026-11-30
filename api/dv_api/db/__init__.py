"""Database access: connection helper and the migration runner."""

import os

import psycopg


def connect(
    url: str | None = None, *, autocommit: bool = False, connect_timeout: int | None = None
) -> psycopg.Connection:
    """Open a connection to DATABASE_URL (or the given URL)."""
    dsn = url or os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not set")
    return psycopg.connect(dsn, autocommit=autocommit, connect_timeout=connect_timeout)
