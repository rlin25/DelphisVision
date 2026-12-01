"""Shared harness for the budget tests (DV-071): scenario S10 and drill C7.

The real app against the real Postgres and Redis, Hindsight faked at the ``MemoryLayer`` protocol.
The worker (``process_message``, DV-033) does not exist yet, so :func:`process` plays its
classifier and ledger steps (ghost-state-machine.md section 1, c and i) with a fixed model reply
instead of a paid call: one ``classify_and_record`` per message, then the outbox publish.
"""

import json
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
import redis
from config_values import CONTRACT, ENV
from drift.contract_tools import ContractClient

from dv_api.classifier import ModelReply, ModelRequest, classify_and_record
from dv_api.config import Config, load_config
from dv_api.db.migrate import migrate
from dv_api.main import app
from dv_api.memory import BankConfig, InMemoryMemoryLayer
from dv_api.outbox import publish_sandbox, stream_key
from dv_api.seed import load_moment, load_seed

REPO = Path(__file__).resolve().parents[1]
V1 = "/delphisvision/api/v1"

# One classifier call: 800 input and 40 output tokens at the contract's Haiku price.
TOKENS_IN, TOKENS_OUT = 800, 40
CALL_COST = Decimal("0.000100")
NOT_DECISION = json.dumps(
    {
        "label": "not_decision",
        "target_decision_id": None,
        "confidence": 0.95,
        "statement": None,
        "title": None,
        "team": None,
    }
)


class FixedModel:
    """A recorded reply for every request; never calls a provider."""

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelReply:
        self.requests.append(request)
        return ModelReply(NOT_DECISION, TOKENS_IN, TOKENS_OUT, "end_turn")


def prepared_db(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[psycopg.Connection]:
    if not os.environ.get("REDIS_URL"):
        pytest.skip("REDIS_URL not set; run `make test` for Redis tests")
    monkeypatch.setenv("DATABASE_URL", db_url)
    seed = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, seed, now=load_moment({"SEED_CLOCK": "2026-12-02"}))
        yield c


def budget_config(**budget: float | bool) -> Config:
    config = load_config(CONTRACT, ENV)
    return config.model_copy(update={"budget": config.budget.model_copy(update=budget)})


@contextmanager
def running_app(config: Config) -> Iterator[ContractClient]:
    """The app with ``config`` in place of the contract's, a fake enqueuer and fake Hindsight."""
    with ContractClient(app, base_url="https://app.test", client=("172.18.0.9", 40000)) as client:
        memory = InMemoryMemoryLayer()
        memory.create_bank("dv-seed", BankConfig())
        app.state.memory = memory
        app.state.enqueue_message = lambda message_id: None
        app.state.config = config
        yield client


def new_visitor(client: ContractClient) -> dict[str, Any]:
    """Start a fresh session (a new browser): clears the cookie, comes from a new address."""
    client.cookies.clear()
    client.headers["X-Forwarded-For"] = f"203.0.113.{uuid.uuid4().int % 250 + 1}"
    response = client.post(f"{V1}/session")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def message(text: str = "Actually, let's push the launch back a month") -> dict[str, str]:
    return {
        "source": "sim",
        "author_id": "visitor",
        "text": text,
        "transaction_id": str(uuid.uuid4()),
        "origin": "external",
    }


def process(db_url: str, config: Config, model: FixedModel, message_id: str) -> uuid.UUID:
    """The worker's classifier and ledger steps for one queued message; publishes its events."""
    with psycopg.connect(db_url) as conn:
        row = conn.execute(
            "SELECT sandbox_id, text FROM messages WHERE message_id = %s", (message_id,)
        ).fetchone()
        assert row is not None
        sandbox_id, text = row
        classify_and_record(
            conn,
            text,
            [],
            client=model,
            config=config,
            sandbox_id=sandbox_id,
            message_id=uuid.UUID(message_id),
        )
        conn.execute("UPDATE messages SET status = 'dropped' WHERE message_id = %s", (message_id,))
        conn.commit()
        r = redis.Redis.from_url(os.environ["REDIS_URL"])
        try:
            publish_sandbox(conn, r, sandbox_id)
        finally:
            r.close()
    return uuid.UUID(str(sandbox_id))


def usage_events(sandbox_id: uuid.UUID) -> list[dict[str, Any]]:
    """Every ``usage.updated`` envelope on the sandbox's Redis stream, in order."""
    r = redis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    try:
        entries = r.xrange(stream_key(sandbox_id))
    finally:
        r.close()
    envelopes = [json.loads(fields["data"]) for _, fields in entries]
    return [e for e in envelopes if e["type"] == "usage.updated"]
