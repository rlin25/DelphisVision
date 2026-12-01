import hashlib

import psycopg

from dv_api.db.migrate import MIGRATIONS_DIR, migrate


CONTRACT_TABLES = {
    "sandboxes",
    "sessions",
    "people",
    "decisions",
    "decision_versions",
    "decision_people",
    "decision_edges",
    "messages",
    "ghosts",
    "review_actions",
    "decision_evidence",
    "event_log",
    "usage_ledger",
    "dead_letters",
}


# 0001 is the contract schema as first applied; it is frozen (applied files are never edited).
# Later contract changes are new numbered files, and the drift test
# test_migrations_build_the_contract_schema checks that all of them together build schema.sql.
INITIAL_SHA256 = "083ca6214c5005721a1a731d9270e8c9291d837e6de6695505fd42ccb7f85f2b"
MIGRATIONS = ["0001_schema.sql", "0002_evidence_observation.sql"]


def test_initial_migration_is_frozen() -> None:
    initial = (MIGRATIONS_DIR / "0001_schema.sql").read_bytes()
    assert hashlib.sha256(initial).hexdigest() == INITIAL_SHA256


def test_migrate_creates_contract_tables_and_is_idempotent(conn: psycopg.Connection) -> None:
    assert migrate(conn) == MIGRATIONS
    assert migrate(conn) == []

    tables = {
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM information_schema.tables"
            " WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
    }
    assert tables == CONTRACT_TABLES | {"schema_migrations"}
    views = conn.execute("SELECT count(*) FROM pg_views WHERE viewname = 'daily_spend'")
    assert views.fetchone() == (1,)
    funcs = conn.execute("SELECT count(*) FROM pg_proc WHERE proname = 'next_event_seq'")
    assert funcs.fetchone() == (1,)
