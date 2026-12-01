"""Forward-only SQL migrations.

Each file in ``migrations/`` is applied once, in filename order, inside its own
transaction, and recorded in ``schema_migrations``. ``0001_schema.sql`` is
``contracts/schema.sql`` as first applied, frozen (a test pins its hash). Later
contract changes land as new numbered files, never as edits to applied ones; a
drift test checks that all of them together build ``contracts/schema.sql``.

Run with ``python -m dv_api.db.migrate`` (reads DATABASE_URL).
"""

from pathlib import Path

import psycopg

from dv_api.db import connect

MIGRATIONS_DIR = Path(__file__).parent / "migrations"

# Arbitrary constant key so concurrent runners (API and worker starting together) serialize.
_LOCK_KEY = 0x44565F4D  # "DV_M"


def migration_files() -> list[Path]:
    return sorted(MIGRATIONS_DIR.glob("*.sql"))


def migrate(conn: psycopg.Connection) -> list[str]:
    """Apply pending migrations. Returns the names applied by this call (empty when up to date)."""
    applied_now: list[str] = []
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " name text PRIMARY KEY,"
            " applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {row[0] for row in conn.execute("SELECT name FROM schema_migrations")}
        for path in migration_files():
            if path.name in done:
                continue
            with conn.transaction():
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
            applied_now.append(path.name)
    return applied_now


def main() -> None:
    with connect() as conn:
        applied = migrate(conn)
    print("applied: " + ", ".join(applied) if applied else "schema up to date")


if __name__ == "__main__":
    main()
