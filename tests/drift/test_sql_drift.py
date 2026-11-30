"""Database vs contracts/schema.sql, and the columns behind the API and event contracts.

The database the code builds (its migrations) must equal the database schema.sql builds: same
tables, columns, types, nullability, defaults, enums, constraints, indexes, views and functions.
The mapping tests fail when an OpenAPI field or event envelope field loses its column or its
allowed values drift from the column's.
"""

from collections.abc import Callable
from typing import Any

import psycopg
import pytest

from drift.contract_tools import (
    check_values,
    classifier_schema,
    events_schema,
    introspect,
    openapi,
    schema_diff,
    schema_sql,
)
from dv_api.db.migrate import migrate

Snapshot = dict[str, Any]


def _build_from_contract(url: str) -> Snapshot:
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(schema_sql())
        return introspect(conn)


@pytest.fixture(scope="module")
def contract(fresh_database: Callable[[], str]) -> Snapshot:
    return _build_from_contract(fresh_database())


def test_schema_sql_builds_the_tables(contract: Snapshot) -> None:
    assert "decisions" in contract["columns"]
    assert "draft" not in contract["columns"]
    assert contract["enums"]["team_t"] == ["product", "engineering", "marketing", "finance"]


def test_migrations_build_the_contract_schema(
    contract: Snapshot, fresh_database: Callable[[], str]
) -> None:
    with psycopg.connect(fresh_database()) as conn:
        migrate(conn)
        conn.commit()
        assert schema_diff(contract, introspect(conn)) == []


# ---------------------------------------------------------------------------
# Proof that divergence fails
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ddl", "expected"),
    [
        ("ALTER TABLE decisions DROP COLUMN owner_id", "decisions.owner_id: in schema.sql"),
        ("ALTER TABLE ghosts ALTER COLUMN confidence TYPE numeric", "ghosts.confidence"),
        ("ALTER TABLE sessions ALTER COLUMN spent_usd TYPE numeric(10, 2)", "sessions.spent_usd"),
        ("ALTER TABLE messages ALTER COLUMN channel_id SET NOT NULL", "messages.channel_id"),
        ("ALTER TABLE sessions ADD COLUMN email text", "sessions.email: in code"),
        ("ALTER TYPE team_t ADD VALUE 'legal'", "enums team_t"),
        ("DROP INDEX ghosts_pending_expiry_idx", "indexes ghosts"),
        ("ALTER TABLE decisions DROP CONSTRAINT decisions_title_check", "constraints decisions"),
        (
            "CREATE OR REPLACE VIEW daily_spend AS SELECT date_trunc('day', created_at AT TIME ZONE"
            " 'UTC') AS day_utc, sum(cost_usd) AS spent_usd FROM usage_ledger GROUP BY 1",
            "views daily_spend",
        ),
    ],
)
def test_schema_diff_catches_divergence(
    contract: Snapshot, fresh_database: Callable[[], str], ddl: str, expected: str
) -> None:
    url = fresh_database()
    assert schema_diff(contract, _build_from_contract(url)) == []
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(ddl)
        errors = schema_diff(contract, introspect(conn))
    assert any(expected in e for e in errors), errors


def test_schema_diff_ignores_migration_bookkeeping(
    contract: Snapshot, fresh_database: Callable[[], str]
) -> None:
    url = fresh_database()
    _build_from_contract(url)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("CREATE TABLE schema_migrations (name text PRIMARY KEY)")
        assert schema_diff(contract, introspect(conn)) == []


# ---------------------------------------------------------------------------
# API and event fields have columns that agree with them
# ---------------------------------------------------------------------------

# OpenAPI schema -> (table, {property: column or None when derived, not stored}).
OPENAPI_TABLES: dict[str, tuple[str, dict[str, str | None]]] = {
    "Decision": ("decisions", {}),
    "DecisionVersion": ("decision_versions", {}),
    "Edge": ("decision_edges", {"from": "from_decision", "to": "to_decision"}),
    "Person": ("people", {}),
    "Ghost": ("ghosts", {"competing_with": None}),  # other pending ghosts on the same target
    "MessageIn": ("messages", {}),
    "MessageAccepted": ("messages", {}),
    "ReviewIn": ("review_actions", {}),
}
# Request schemas may accept a subset of a column's values; response schemas must match exactly.
REQUEST_SCHEMAS = {"MessageIn", "ReviewIn"}

COMPATIBLE_TYPES = {
    "string": {"text", "uuid", "timestamp with time zone"},
    "integer": {"integer", "bigint"},
    "number": {"real", "numeric", "double precision"},
    "boolean": {"boolean"},
    "array": {"jsonb"},
    "object": {"jsonb"},
}


def _openapi_cases() -> list[tuple[str, str, str]]:
    schemas = openapi()["components"]["schemas"]
    return [
        (name, prop, OPENAPI_TABLES[name][1].get(prop, prop))
        for name in OPENAPI_TABLES
        for prop in schemas[name]["properties"]
        if OPENAPI_TABLES[name][1].get(prop, prop) is not None
    ]


@pytest.mark.parametrize(("name", "prop", "column"), _openapi_cases())
def test_openapi_field_matches_its_column(
    contract: Snapshot, name: str, prop: str, column: str
) -> None:
    schema = openapi()["components"]["schemas"][name]
    table = OPENAPI_TABLES[name][0]
    field = schema["properties"][prop]
    if "$ref" in field:
        field = openapi()["components"]["schemas"][field["$ref"].rsplit("/", 1)[1]]
    columns = contract["columns"][table]
    assert column in columns, f"{name}.{prop}: no column {table}.{column}"
    kind, nullable, _ = columns[column]
    pg_type = "enum" if kind in contract["enums"] else kind.split("(")[0]
    assert pg_type == "enum" or pg_type in COMPATIBLE_TYPES[field["type"]], (
        f"{name}.{prop} is {field['type']}, column {table}.{column} is {kind}"
    )
    if nullable and name not in REQUEST_SCHEMAS:
        assert field.get("nullable") or prop not in schema.get("required", []), (
            f"{name}.{prop} is required and not nullable, but {table}.{column} allows NULL"
        )
    if prop in schema.get("required", []) and not field.get("nullable"):
        assert not nullable, f"{name}.{prop} is required, but {table}.{column} allows NULL"
    allowed = check_values(contract, table, column)
    if "enum" in field and allowed is not None:
        values = {v for v in field["enum"] if v is not None}
        if name in REQUEST_SCHEMAS:
            assert values <= allowed, f"{name}.{prop} {values} not within {table}.{column}"
        else:
            assert values == allowed, f"{name}.{prop} {values} != {table}.{column} {allowed}"


def test_every_openapi_schema_field_is_mapped_or_derived() -> None:
    schemas = openapi()["components"]["schemas"]
    for name, (_, overrides) in OPENAPI_TABLES.items():
        assert set(overrides) <= set(schemas[name]["properties"]), name


# Event envelope field -> event_log column.
ENVELOPE_COLUMNS = {
    "event_id": "stream_id",  # assigned when the outbox publisher appends to Redis
    "sandbox_id": "sandbox_id",
    "type": "type",
    "version_counter": "seq",
    "origin": "origin",
    "transaction_id": "transaction_id",
    "ts": "ts",
    "caused_by_visitor": "caused_by_visitor",
    "payload": "payload",
}


def test_event_envelope_matches_event_log(contract: Snapshot) -> None:
    envelope = events_schema()
    assert set(envelope["properties"]) == set(ENVELOPE_COLUMNS)
    columns = contract["columns"]["event_log"]
    for field, column in ENVELOPE_COLUMNS.items():
        assert column in columns, f"envelope {field}: no column event_log.{column}"
        if field in envelope["required"] and field != "event_id":
            assert not columns[column][1], f"envelope {field} is required; event_log.{column} NULL"
    assert set(envelope["properties"]["origin"]["enum"]) == check_values(
        contract, "event_log", "origin"
    )


def test_classifier_output_fits_the_ghost_columns(contract: Snapshot) -> None:
    labels = set(classifier_schema()["properties"]["label"]["enum"]) - {"not_decision"}
    assert labels == check_values(contract, "ghosts", "kind")
    team = {v for v in classifier_schema()["properties"]["team"]["enum"] if v is not None}
    assert team == check_values(contract, "ghosts", "proposed_team")
    limits = {
        d for d in contract["constraints"]["ghosts"] if "char_length" in d and "proposed_" in d
    }
    assert any("proposed_text" in d and "400" in d for d in limits), limits
    assert any("proposed_title" in d and "80" in d for d in limits), limits
    assert classifier_schema()["properties"]["statement"]["maxLength"] <= 400
    assert classifier_schema()["properties"]["title"]["maxLength"] <= 80
