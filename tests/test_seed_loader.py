import json
from datetime import UTC, date, datetime
from pathlib import Path

import jsonschema
import psycopg
import pytest
import yaml

from dv_api.db.migrate import migrate
from dv_api.seed import load_moment, load_seed, render_tokens

REPO = Path(__file__).resolve().parent.parent
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
CLOCK = load_moment({"SEED_CLOCK": "2026-12-02"})

COUNTED_TABLES = (
    "sandboxes",
    "people",
    "decisions",
    "decision_versions",
    "decision_edges",
    "decision_people",
    "decision_evidence",
)


def _counts(conn: psycopg.Connection) -> dict[str, int]:
    counts = {}
    for table in COUNTED_TABLES:
        row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
        assert row is not None
        counts[table] = row[0]
    return counts


def test_seed_clock_pins_load_moment() -> None:
    assert CLOCK == datetime(2026, 12, 2, tzinfo=UTC)
    assert load_moment({}).tzinfo is UTC


def test_render_tokens() -> None:
    d = date(2026, 12, 2)
    assert render_tokens("for {{date_long:+49}}.", d) == "for January 20."
    assert render_tokens("to {{date_short:+70}} and {{date_long:+84}}", d) == (
        "to Feb 10 and February 24"
    )
    with pytest.raises(ValueError):
        render_tokens("{{date_iso:+1}}", d)


def test_loader_builds_seed_sandbox_and_is_idempotent(conn: psycopg.Connection) -> None:
    migrate(conn)
    first = load_seed(conn, SEED, now=CLOCK)
    assert (first.decisions, first.versions, first.edges) == (25, 32, 8)
    after_first = _counts(conn)

    second = load_seed(conn, SEED, now=CLOCK)
    assert second == first
    assert _counts(conn) == after_first
    assert after_first["sandboxes"] == 1
    assert after_first["decisions"] == 25
    assert after_first["decision_versions"] == 32
    assert after_first["decision_edges"] == 8
    assert after_first["decision_evidence"] == 32

    sandbox = conn.execute("SELECT kind, state, bank_id, decision_seq FROM sandboxes").fetchone()
    assert sandbox == ("seed", "ready", "dv-seed", 25)


def test_loader_renders_launch_dates_and_history(conn: psycopg.Connection) -> None:
    migrate(conn)
    load_seed(conn, SEED, now=CLOCK)

    rows = conn.execute(
        "SELECT version, text, source_quote, created_at FROM decision_versions"
        " WHERE decision_id = 'D-004' ORDER BY version"
    ).fetchall()
    assert [r[1] for r in rows] == [
        "Public launch is targeted for January 20.",
        "Public launch moved to February 10.",
        "Public launch moved to February 24.",
    ]
    assert "Feb 24 it is" in rows[2][2]
    assert rows[0][3] == datetime(2026, 6, 25, tzinfo=UTC)  # 160 days before the clock

    leftovers = conn.execute(
        "SELECT count(*) FROM decision_versions WHERE text LIKE '%{{%' OR source_quote LIKE '%{{%'"
    ).fetchone()
    assert leftovers == (0,)

    d004 = conn.execute(
        "SELECT current_version, status FROM decisions WHERE decision_id = 'D-004'"
    ).fetchone()
    assert d004 == (3, "active")
    d015 = conn.execute(
        "SELECT current_version, status FROM decisions WHERE decision_id = 'D-015'"
    ).fetchone()
    assert d015 == (2, "withdrawn")

    evidence = conn.execute(
        "SELECT status, quotes FROM decision_evidence WHERE decision_id = 'D-004' AND version = 3"
    ).fetchone()
    assert evidence is not None
    assert evidence[0] == "ready"
    assert evidence[1] == [{"text": rows[2][2]}]


def test_seed_evidence_quotes_match_openapi(conn: psycopg.Connection) -> None:
    spec = yaml.safe_load((REPO / "contracts" / "openapi.yaml").read_text(encoding="utf-8"))
    detail = spec["components"]["schemas"]["DecisionDetail"]["properties"]
    quotes_schema = detail["evidence"]["items"]["properties"]["quotes"]

    migrate(conn)
    load_seed(conn, SEED, now=CLOCK)
    rows = conn.execute("SELECT quotes FROM decision_evidence").fetchall()
    assert len(rows) == 32
    for (quotes,) in rows:
        assert quotes
        jsonschema.validate(quotes, quotes_schema)
