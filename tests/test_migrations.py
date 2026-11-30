from pathlib import Path

import psycopg

from dv_api.db.migrate import MIGRATIONS_DIR, migrate

REPO = Path(__file__).resolve().parent.parent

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


def test_initial_migration_is_the_contract_schema() -> None:
    contract = (REPO / "contracts" / "schema.sql").read_bytes()
    assert (MIGRATIONS_DIR / "0001_schema.sql").read_bytes() == contract


def test_migrate_creates_contract_tables_and_is_idempotent(conn: psycopg.Connection) -> None:
    assert migrate(conn) == ["0001_schema.sql"]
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
