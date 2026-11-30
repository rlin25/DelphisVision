"""S10 Budget states (seed/golden-cases.json ``scenario_cases``). Implemented by DV-071.

Steps:
    1. Set per_session_usd very low
    2. Send messages until usage crosses 80 percent, then 100 percent

Expect:
    - usage.updated state near_cap then at_capacity
    - At capacity, POST /messages returns 429; viewing and review still work

Each message goes through ``POST /messages`` on the real app, then through the worker's classifier
and ledger steps (``budget_harness.process``, a fixed model reply, no paid call). The meter is read
back from ``GET /usage`` and from the ``usage.updated`` events on the sandbox's Redis stream.

The review endpoint (``POST /reviews/{ghost_id}``) lands with DV-043; the budget gate lives only in
``POST /messages``, so nothing here can refuse a review. Viewing is checked on every read route.
"""

import json
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from budget_harness import (
    CALL_COST,
    V1,
    FixedModel,
    budget_config,
    message,
    new_visitor,
    prepared_db,
    process,
    running_app,
    usage_events,
)
from jsonschema import Draft202012Validator

REPO = Path(__file__).resolve().parents[2]
EVENTS = Draft202012Validator(
    json.loads((REPO / "contracts" / "events.schema.json").read_text(encoding="utf-8"))
)
# 4.5 calls' worth: three calls stay ok (0.0003 < 0.00036), the fourth is near_cap, the fifth
# reaches the limit.
PER_SESSION = float(CALL_COST * Decimal("4.5"))


@pytest.fixture
def db(
    db_url: str, monkeypatch: pytest.MonkeyPatch, config_env: None
) -> Iterator[psycopg.Connection]:
    yield from prepared_db(db_url, monkeypatch)


def test_s10_budget_states(db_url: str, db: psycopg.Connection) -> None:
    config = budget_config(per_session_usd=PER_SESSION)
    model = FixedModel()
    with running_app(config) as client:
        session = new_visitor(client)
        assert session["usage"]["state"] == "ok"
        assert session["usage"]["limit_usd"] == pytest.approx(PER_SESSION)

        states: list[str] = []
        sandbox_id = None
        for _ in range(10):
            sent = client.post(f"{V1}/messages", json=message())
            if sent.status_code == 429:
                break
            assert sent.status_code == 202, sent.text
            sandbox_id = process(db_url, config, model, sent.json()["message_id"])
            states.append(client.get(f"{V1}/usage").json()["state"])
        else:
            pytest.fail("the budget never refused a message")

        # The meter crosses 80 percent, then 100 percent; the next message is refused.
        assert states == ["ok", "ok", "ok", "near_cap", "at_capacity"]
        assert (sent.json()["code"], len(model.requests)) == ("at_capacity", 5)
        assert "demo is at capacity" in sent.json()["message"]
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (5,)

        # usage.updated reached the stream once per counted call, schema-valid, near_cap then
        # at_capacity.
        assert sandbox_id is not None
        events = usage_events(sandbox_id)
        for envelope in events:
            assert not list(EVENTS.iter_errors(envelope))
        assert [e["payload"]["state"] for e in events] == states
        assert events[-1]["payload"]["used"] == pytest.approx(float(CALL_COST * 5))
        assert events[-1]["payload"]["limit"] == pytest.approx(PER_SESSION)

        # Viewing still works at capacity.
        usage = client.get(f"{V1}/usage")
        assert usage.status_code == 200
        assert usage.json()["state"] == "at_capacity"
        assert usage.json()["messages_remaining_estimate"] == 0
        assert usage.json()["global_state"] == "ok"
        assert client.get(f"{V1}/graph").status_code == 200
        assert client.get(f"{V1}/decisions/D-004").status_code == 200
        assert client.post(f"{V1}/session").json()["usage"]["state"] == "at_capacity"

        # Refused messages cost nothing: no row, no model call, no ledger row.
        again = client.post(f"{V1}/messages", json=message())
        assert again.status_code == 429
        assert len(model.requests) == 5
        assert db.execute("SELECT count(*) FROM usage_ledger").fetchone() == (5,)

        # A fresh visitor has a fresh meter: the cap is per session.
        other = new_visitor(client)
        assert other["usage"]["state"] == "ok"
        assert client.post(f"{V1}/messages", json=message()).status_code == 202
