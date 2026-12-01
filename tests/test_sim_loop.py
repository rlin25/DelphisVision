"""DV-051 Done when: "A typed message becomes a ghost; approve moves a node".

The sim chat's whole loop, end to end, through the HTTP surface the web app uses
(``web/lib/api/client.ts``): ``POST /session``, ``GET /graph``, ``GET /events`` (SSE),
``POST /messages``, ``POST /reviews/{ghost_id}``.

The real app runs in uvicorn on a loopback socket (no published port) against the real Postgres
and Redis. The Celery hop is replaced by running ``process_message`` in-process on the message ID
the API enqueued, with the in-memory ``MemoryLayer`` fake and the golden case's ``example_output``
as the recorded classifier reply (no model is called). Every API response is checked against
``contracts/openapi.yaml`` and every streamed event against ``contracts/events.schema.json``.
"""

import json
import os
import queue
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import psycopg
import pytest
import redis
import uvicorn
from config_values import CONTRACT, ENV
from drift.contract_tools import check_response, event_errors

from dv_api.classifier import RecordedModelClient
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.main import app
from dv_api.memory import BankConfig, InMemoryMemoryLayer
from dv_api.seed import load_moment, load_seed
from dv_api.worker.process import WorkerDeps, process_message

REPO = Path(__file__).resolve().parents[1]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
GOLDEN = {
    c["id"]: c
    for c in json.loads((REPO / "seed" / "golden-cases.json").read_text())["message_cases"]
}
CONFIG = load_config(CONTRACT, ENV)
API = "/delphisvision/api/v1"
WAIT = 5.0


@dataclass
class Stream:
    """One SSE connection read on a background thread; ``events`` gets each parsed envelope."""

    response: httpx2.Response
    events: "queue.Queue[dict[str, Any]]" = field(default_factory=queue.Queue)

    def until(self, event_type: str) -> list[dict[str, Any]]:
        """Events up to and including the first of ``event_type``."""
        seen: list[dict[str, Any]] = []
        deadline = time.monotonic() + WAIT
        while True:
            envelope = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
            assert event_errors(envelope) == []
            seen.append(envelope)
            if envelope["type"] == event_type:
                return seen


@dataclass
class Visitor:
    """A browser: one cookie, the API, the event stream, and the queued message IDs."""

    http: httpx2.Client
    cookie: str
    queued: list[uuid.UUID]

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> httpx2.Response:
        response = self.http.request(
            method, f"{API}{path}", json=body, headers={"Cookie": f"dv_session={self.cookie}"}
        )
        check_response(response)
        return response

    def graph(self) -> dict[str, Any]:
        response = self.call("GET", "/graph")
        assert response.status_code == 200
        return response.json()

    def stream(self) -> Stream:
        request = self.http.build_request(
            "GET", f"{API}/events", headers={"Cookie": f"dv_session={self.cookie}"}
        )
        response = self.http.send(request, stream=True)
        assert response.status_code == 200
        stream = Stream(response)

        def read() -> None:
            data: list[str] = []
            try:
                for line in response.iter_lines():
                    if line.startswith("data: "):
                        data.append(line[6:])
                    elif line == "" and data:
                        stream.events.put(json.loads("\n".join(data)))
                        data = []
            except (httpx2.HTTPError, RuntimeError):
                return  # closed by the test

        threading.Thread(target=read, daemon=True).start()
        return stream

    def send(self, text: str) -> uuid.UUID:
        """POST /messages exactly as the chat panel does (client.ts ``postMessage``)."""
        response = self.call(
            "POST",
            "/messages",
            {
                "source": "sim",
                "author_id": "visitor",
                "text": text,
                "transaction_id": str(uuid.uuid4()),
                "origin": "external",
            },
        )
        assert response.status_code == 202, response.text
        assert response.json()["status"] == "queued"
        message_id = uuid.UUID(response.json()["message_id"])
        assert self.queued[-1] == message_id
        return message_id

    def review(self, ghost_id: str, action: str) -> httpx2.Response:
        """POST /reviews/{ghost_id} exactly as the chat panel does (client.ts ``postReview``)."""
        return self.call(
            "POST",
            f"/reviews/{ghost_id}",
            {
                "action": action,
                "transaction_id": str(uuid.uuid4()),
                "origin": "external",
                "actor_id": "visitor",
            },
        )


@pytest.fixture
def r() -> Iterator[redis.Redis]:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL not set; run `make test` for Redis tests")
    client = redis.Redis.from_url(url)
    yield client
    client.close()


@pytest.fixture
def db(db_url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"}))
    return db_url


@pytest.fixture
def visitor(db: str, r: redis.Redis, config_env: None) -> Iterator[Visitor]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            app, log_level="warning", ws="none", lifespan="on", timeout_graceful_shutdown=1
        )
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + WAIT
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.02)
    memory = InMemoryMemoryLayer()
    memory.create_bank("dv-seed", BankConfig())
    queued: list[uuid.UUID] = []
    app.state.memory = memory
    app.state.enqueue_message = queued.append
    app.state.enqueue_retain = lambda *args: None
    app.state.enqueue_prompt_sync = lambda *args: None
    http = httpx2.Client(
        base_url=f"http://127.0.0.1:{port}",
        timeout=httpx2.Timeout(WAIT, read=None),
        headers={"X-Forwarded-For": f"203.0.113.{uuid.uuid4().int % 250 + 1}"},
    )
    try:
        started = http.post(f"{API}/session")
        check_response(started)
        assert started.status_code == 200, started.text
        cookie = started.cookies.get("dv_session")
        assert cookie
        yield Visitor(http, cookie, queued)
    finally:
        http.close()
        server.should_exit = True
        thread.join(WAIT)
        sock.close()


def run_worker(db_url: str, r: redis.Redis, message_id: uuid.UUID, case_id: str) -> str:
    """The ``dv.process_message`` task, in-process, with a recorded classifier reply."""
    case = GOLDEN[case_id]
    reply = {"text": json.dumps(case["example_output"]), "tokens_in": 760, "tokens_out": 40}
    deps = WorkerDeps(
        config=CONFIG,
        memory=app.state.memory,
        client=RecordedModelClient([{"message_text": case["text"], "reply": reply}]),
        redis=r,  # publish right after commit, as the worker does
    )
    with psycopg.connect(db_url, autocommit=True) as conn:
        outcome = process_message(conn, message_id, deps)
    assert outcome.status == "processed" and outcome.ghost_id is not None, outcome
    return outcome.ghost_id


def _decision(graph: dict[str, Any], decision_id: str) -> dict[str, Any]:
    return next(d for d in graph["decisions"] if d["decision_id"] == decision_id)


def test_a_typed_message_becomes_a_ghost_and_approve_moves_the_node(
    visitor: Visitor, db: str, r: redis.Redis
) -> None:
    before = visitor.graph()
    d004 = _decision(before, "D-004")
    assert before["ghosts"] == []
    nodes_before = [v for v in before["versions"] if v["decision_id"] == "D-004"]
    assert len(nodes_before) == d004["current_version"]
    stream = visitor.stream()

    # A typed message becomes a ghost: on the stream, and in GET /graph.
    case = GOLDEN["G01"]  # "Actually, let's push the launch back a month" -> D-004
    message_id = visitor.send(case["text"])
    ghost_id = run_worker(db, r, message_id, "G01")
    proposed = stream.until("ghost.proposed")[-1]
    assert proposed["payload"]["ghost_id"] == ghost_id
    assert proposed["payload"]["message_id"] == str(message_id)
    assert proposed["payload"]["target_decision_id"] == "D-004"
    assert proposed["payload"]["base_version"] == d004["current_version"]
    assert proposed["payload"]["proposed_text"] == case["example_output"]["statement"]
    assert int(proposed["version_counter"]) > int(before["last_event_id"].split("-")[0])

    with_ghost = visitor.graph()
    assert [(g["ghost_id"], g["status"]) for g in with_ghost["ghosts"]] == [(ghost_id, "pending")]
    assert _decision(with_ghost, "D-004") == d004  # a ghost is not yet a change

    # Approve moves the node: D-004 gains a version, on the stream and in GET /graph.
    approved = visitor.review(ghost_id, "approve")
    assert approved.status_code == 200
    new_version = d004["current_version"] + 1
    assert approved.json() == {
        "ghost_id": ghost_id,
        "result": "applied",
        "decision_id": "D-004",
        "version": new_version,
    }
    revised = stream.until("decision.revised")[-1]
    assert revised["payload"]["ghost_id"] == ghost_id
    assert revised["payload"]["decision_id"] == "D-004"
    assert (revised["payload"]["previous_version"], revised["payload"]["version"]) == (
        d004["current_version"],
        new_version,
    )
    assert revised["payload"]["text"] == case["example_output"]["statement"]
    assert revised["caused_by_visitor"] is True
    assert revised["version_counter"] > proposed["version_counter"]

    after = visitor.graph()
    assert after["ghosts"] == []
    assert _decision(after, "D-004")["current_version"] == new_version
    nodes = sorted(
        (v["version"], v["text"]) for v in after["versions"] if v["decision_id"] == "D-004"
    )
    assert nodes[-1] == (new_version, case["example_output"]["statement"])
    assert len(nodes) == len(nodes_before) + 1
    assert after["last_event_id"] == revised["event_id"]


def test_reject_removes_the_ghost_and_leaves_the_graph(
    visitor: Visitor, db: str, r: redis.Redis
) -> None:
    before = visitor.graph()
    stream = visitor.stream()
    message_id = visitor.send(GOLDEN["G05"]["text"])  # "Switch the release train to Tuesdays"
    ghost_id = run_worker(db, r, message_id, "G05")
    assert stream.until("ghost.proposed")[-1]["payload"]["ghost_id"] == ghost_id

    rejected = visitor.review(ghost_id, "reject")
    assert rejected.status_code == 200
    assert rejected.json()["result"] == "rejected"
    gone = stream.until("ghost.rejected")[-1]
    assert gone["payload"]["ghost_id"] == ghost_id

    after = visitor.graph()
    assert after["ghosts"] == []
    assert after["decisions"] == before["decisions"]
    assert after["versions"] == before["versions"]
