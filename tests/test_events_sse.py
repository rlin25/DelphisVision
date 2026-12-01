"""``GET /v1/events`` over SSE (DV-024), including scenario S11 (SSE catch-up).

Runs the real app in uvicorn on a loopback socket inside the test container (no published port),
against the real Postgres and Redis that ``make test`` provides. Events reach the stream through
the DV-023 outbox, exactly as they will in production.
"""

import asyncio
import json
import os
import queue
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx2
import psycopg
import pytest
import redis
import uvicorn
from drift.contract_tools import event_errors

from dv_api import events, outbox
from dv_api.db.migrate import migrate
from dv_api.events import parse_event_id
from dv_api.main import app

EVENTS_PATH = "/delphisvision/api/v1/events"
WAIT = 5.0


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
    with psycopg.connect(db_url) as c:
        migrate(c)
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


@pytest.fixture
def aconn(db: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(db, autocommit=True) as c:
        yield c


@pytest.fixture
def base_url(
    db: str, r: redis.Redis, config_env: None, monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    monkeypatch.setenv("SSE_HEARTBEAT_SECONDS", "0.3")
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
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(WAIT)
    sock.close()


def _session(conn: psycopg.Connection, r: redis.Redis) -> tuple[uuid.UUID, uuid.UUID]:
    """A ready visitor sandbox with a session. Returns (sandbox_id, session_id)."""
    sbx, session = uuid.uuid4(), uuid.uuid4()
    with conn.transaction():
        conn.execute(
            "INSERT INTO sandboxes (sandbox_id, kind, state, bank_id, expires_at)"
            " VALUES (%s, 'visitor', 'ready', %s, now() + interval '1 hour')",
            (sbx, f"test-{sbx}"),
        )
        conn.execute(
            "INSERT INTO sessions (session_id, sandbox_id, ip_hash) VALUES (%s, %s, 'test')",
            (session, sbx),
        )
    r.delete(outbox.stream_key(sbx))
    return sbx, session


def _emit(conn: psycopg.Connection, r: redis.Redis, sbx: uuid.UUID, n: int) -> list[int]:
    """Commit ``n`` events through the outbox and publish them, as an approval would."""
    with conn.transaction():
        seqs = [
            outbox.write_event(
                conn,
                sbx,
                "usage.updated",
                transaction_id=uuid.uuid4(),
                origin="system",
                payload={"used": 0.01, "limit": 0.15, "state": "ok"},
            )
            for _ in range(n)
        ]
    outbox.publish_sandbox(conn, r, sbx)
    return seqs


@dataclass
class Listener:
    """One SSE connection read on a background thread. ``messages`` gets (kind, id, data)."""

    response: httpx2.Response
    messages: "queue.Queue[tuple[str, str | None, Any]]" = field(default_factory=queue.Queue)

    def next(self, timeout: float = WAIT) -> tuple[str, str | None, Any]:
        return self.messages.get(timeout=timeout)

    def next_event(self, timeout: float = WAIT) -> tuple[str | None, dict[str, Any]]:
        deadline = time.monotonic() + timeout
        while True:
            kind, event_id, data = self.next(max(0.01, deadline - time.monotonic()))
            if kind == "event":
                assert event_errors(data) == []  # contracts/events.schema.json
                return event_id, data

    def assert_quiet(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            try:
                kind, event_id, data = self.next(left)
            except queue.Empty:
                return
            assert kind != "event", f"unexpected event {event_id}: {data}"


Listen = Callable[..., "Listener"]


@pytest.fixture
def listen(base_url: str) -> Iterator[Listen]:
    clients: list[httpx2.Client] = []
    responses: list[httpx2.Response] = []

    def open_stream(session: uuid.UUID, last_event_id: str | None = None) -> Listener:
        client = httpx2.Client(base_url=base_url, timeout=httpx2.Timeout(WAIT, read=None))
        clients.append(client)
        headers = {"Cookie": f"dv_session={session}"}
        if last_event_id is not None:
            headers["Last-Event-ID"] = last_event_id
        request = client.build_request("GET", EVENTS_PATH, headers=headers)
        response = client.send(request, stream=True)
        responses.append(response)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        listener = Listener(response)

        def read() -> None:
            event_id: str | None = None
            data: list[str] = []
            try:
                for line in response.iter_lines():
                    if line.startswith(":"):
                        listener.messages.put(("comment", None, line))
                    elif line.startswith("retry:"):
                        listener.messages.put(("retry", None, line))
                    elif line.startswith("id: "):
                        event_id = line[4:]
                    elif line.startswith("data: "):
                        data.append(line[6:])
                    elif line == "" and data:
                        listener.messages.put(("event", event_id, json.loads("\n".join(data))))
                        event_id, data = None, []
            except (httpx2.HTTPError, RuntimeError):
                return  # closed by the test
            listener.messages.put(("end", None, None))  # closed by the server

        threading.Thread(target=read, daemon=True).start()
        first = listener.next()
        assert first[0] == "retry"
        return listener

    yield open_stream
    for response in responses:
        response.close()
    for client in clients:
        client.close()


def _close(listener: Listener) -> None:
    listener.response.close()


# --- S11: SSE catch-up -------------------------------------------------------------------------


def test_s11_reconnect_with_last_event_id_receives_missed_events_once_in_order(
    aconn: psycopg.Connection, r: redis.Redis, listen: Listen
) -> None:
    sbx, session = _session(aconn, r)

    # Client applies events seq 1 to 5 and disconnects.
    first = listen(session)
    _emit(aconn, r, sbx, 5)
    applied = [first.next_event() for _ in range(5)]
    assert [data["version_counter"] for _, data in applied] == [1, 2, 3, 4, 5]
    assert [event_id for event_id, _ in applied] == [d["event_id"] for _, d in applied]
    last_event_id = applied[-1][0]
    assert last_event_id == "5-0"
    _close(first)

    # Three more events occur.
    _emit(aconn, r, sbx, 3)

    # Client reconnects with Last-Event-ID of seq 5: receives seq 6, 7, 8 exactly once, in order.
    second = listen(session, last_event_id)
    caught_up = [second.next_event() for _ in range(3)]
    assert [data["version_counter"] for _, data in caught_up] == [6, 7, 8]
    assert [event_id for event_id, _ in caught_up] == ["6-0", "7-0", "8-0"]
    for _, data in caught_up:
        assert data["sandbox_id"] == str(sbx)
        assert data["type"] == "usage.updated"
    second.assert_quiet(0.8)

    # The resumed connection keeps going live after the catch-up, still without duplicates.
    _emit(aconn, r, sbx, 1)
    event_id, data = second.next_event()
    assert (event_id, data["version_counter"]) == ("9-0", 9)
    second.assert_quiet(0.5)


def test_reconnect_when_already_current_sends_nothing_old(
    aconn: psycopg.Connection, r: redis.Redis, listen: Listen
) -> None:
    sbx, session = _session(aconn, r)
    _emit(aconn, r, sbx, 4)
    listener = listen(session, "4-0")
    listener.assert_quiet(0.8)
    _emit(aconn, r, sbx, 1)
    assert listener.next_event()[1]["version_counter"] == 5


def test_without_last_event_id_the_stream_starts_after_the_newest_entry(
    aconn: psycopg.Connection, r: redis.Redis, listen: Listen
) -> None:
    sbx, session = _session(aconn, r)
    _emit(aconn, r, sbx, 3)
    listener = listen(session)
    listener.assert_quiet(0.8)
    _emit(aconn, r, sbx, 1)
    assert listener.next_event()[1]["version_counter"] == 4


def test_start_position_is_fixed_before_the_response_opens(
    aconn: psycopg.Connection,
    r: redis.Redis,
    base_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that sees the stream open and fetches /graph must get every later event."""
    sbx, session = _session(aconn, r)
    real_top_seq = events._top_seq

    async def slow_top_seq(*args: Any) -> int:  # noqa: ANN401
        await asyncio.sleep(0.5)
        return await real_top_seq(*args)

    monkeypatch.setattr(events, "_top_seq", slow_top_seq)
    headers = {"Cookie": f"dv_session={session}"}
    with httpx2.Client(base_url=base_url, timeout=WAIT) as client:
        with client.stream("GET", EVENTS_PATH, headers=headers) as response:
            _emit(aconn, r, sbx, 1)  # the headers are in, so the stream is open
            deadline = time.monotonic() + 2.0
            for line in response.iter_lines():
                if line.startswith("data: "):
                    assert json.loads(line[6:])["version_counter"] == 1
                    return
                if time.monotonic() > deadline:
                    break
    pytest.fail("the event published after the stream opened was skipped")


def test_first_frame_carries_an_id_so_an_idle_client_can_resume(
    aconn: psycopg.Connection, r: redis.Redis, base_url: str, listen: Listen
) -> None:
    """A browser that drops before its first event still reconnects with a Last-Event-ID."""
    sbx, session = _session(aconn, r)
    for already_published in (0, 3):
        _emit(aconn, r, sbx, already_published)
        headers = {"Cookie": f"dv_session={session}"}
        first_frame: list[str] = []
        with httpx2.Client(base_url=base_url, timeout=WAIT) as client:
            with client.stream("GET", EVENTS_PATH, headers=headers) as response:
                for line in response.iter_lines():
                    if line == "":
                        break
                    first_frame.append(line)
        ids = [line[4:] for line in first_frame if line.startswith("id: ")]
        assert ids == [f"{already_published}-0"]

    _emit(aconn, r, sbx, 2)
    listener = listen(session, ids[0])
    assert [listener.next_event()[1]["version_counter"] for _ in range(2)] == [4, 5]


def test_redis_failure_at_start_ends_a_200_stream_so_the_browser_retries(
    aconn: psycopg.Connection,
    r: redis.Redis,
    base_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, session = _session(aconn, r)

    async def broken_top_seq(*args: Any) -> int:  # noqa: ANN401
        raise redis.ConnectionError("redis is down")

    monkeypatch.setattr(events, "_top_seq", broken_top_seq)
    with httpx2.Client(base_url=base_url, timeout=WAIT) as client:
        response = client.get(EVENTS_PATH, headers={"Cookie": f"dv_session={session}"})
    assert response.status_code == 200
    assert response.text == f"retry: {events.RETRY_MS}\n\n"


# --- heartbeat -----------------------------------------------------------------------------------


def test_idle_stream_sends_heartbeat_comments(
    aconn: psycopg.Connection, r: redis.Redis, listen: Listen
) -> None:
    _, session = _session(aconn, r)
    listener = listen(session)
    kinds = [listener.next(timeout=2.0)[0] for _ in range(2)]
    assert kinds == ["comment", "comment"]


# --- system.resync -------------------------------------------------------------------------------


def test_trimmed_stream_sends_resync_then_continues_live(
    aconn: psycopg.Connection, r: redis.Redis, listen: Listen
) -> None:
    sbx, session = _session(aconn, r)
    _emit(aconn, r, sbx, 10)
    r.xtrim(outbox.stream_key(sbx), maxlen=3, approximate=False)  # holds 8, 9, 10

    listener = listen(session, "4-0")
    event_id, resync = listener.next_event()
    assert resync["type"] == "system.resync"
    assert resync["payload"] == {"reason": "stream_trimmed"}
    assert resync["sandbox_id"] == str(sbx)
    assert resync["origin"] == "system"
    assert (event_id, resync["event_id"], resync["version_counter"]) == ("10-0", "10-0", 10)
    for name in ("transaction_id", "ts"):
        assert resync[name]
    listener.assert_quiet(0.5)

    _emit(aconn, r, sbx, 1)
    assert listener.next_event()[1]["version_counter"] == 11


def test_stream_that_lost_everything_after_the_id_sends_resync(
    aconn: psycopg.Connection, r: redis.Redis, listen: Listen
) -> None:
    sbx, session = _session(aconn, r)
    _emit(aconn, r, sbx, 6)
    r.delete(outbox.stream_key(sbx))

    listener = listen(session, "2-0")
    _, resync = listener.next_event()
    assert resync["type"] == "system.resync"
    assert resync["payload"]["reason"] == "stream_trimmed"
    assert resync["version_counter"] == 6


def test_id_ahead_of_the_sandbox_sends_resync_sandbox_reprovisioned(
    aconn: psycopg.Connection, r: redis.Redis, listen: Listen
) -> None:
    sbx, session = _session(aconn, r)
    _emit(aconn, r, sbx, 2)
    listener = listen(session, "40-0")
    _, resync = listener.next_event()
    assert resync["payload"] == {"reason": "sandbox_reprovisioned"}
    assert resync["version_counter"] == 2
    _emit(aconn, r, sbx, 1)
    assert listener.next_event()[1]["version_counter"] == 3


def test_id_on_the_stream_but_not_yet_marked_published_is_not_a_resync(
    aconn: psycopg.Connection, r: redis.Redis, listen: Listen
) -> None:
    """The publisher XADDs before it commits published_at; a client can reconnect in between."""
    sbx, session = _session(aconn, r)
    _emit(aconn, r, sbx, 3)
    aconn.execute(
        "UPDATE event_log SET published_at = NULL, stream_id = NULL"
        " WHERE sandbox_id = %s AND seq = 3",
        (sbx,),
    )
    listener = listen(session, "3-0")
    listener.assert_quiet(0.5)
    _emit(aconn, r, sbx, 1)
    event_id, data = listener.next_event()
    assert (event_id, data["type"]) == ("4-0", "usage.updated")


def test_unparseable_last_event_id_sends_resync(
    aconn: psycopg.Connection, r: redis.Redis, listen: Listen
) -> None:
    sbx, session = _session(aconn, r)
    _emit(aconn, r, sbx, 2)
    listener = listen(session, "not-an-id")
    _, resync = listener.next_event()
    assert resync["type"] == "system.resync"
    assert resync["version_counter"] == 2


# --- session and isolation -----------------------------------------------------------------------


def test_events_require_a_session(base_url: str, aconn: psycopg.Connection) -> None:
    with httpx2.Client(base_url=base_url, timeout=WAIT) as client:
        assert client.get(EVENTS_PATH).status_code == 404
        response = client.get(EVENTS_PATH, headers={"Cookie": f"dv_session={uuid.uuid4()}"})
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"
        assert client.get(EVENTS_PATH, headers={"Cookie": "dv_session=garbage"}).status_code == 404


def test_a_session_only_sees_its_own_sandbox(
    aconn: psycopg.Connection, r: redis.Redis, listen: Listen
) -> None:
    sbx_a, session_a = _session(aconn, r)
    sbx_b, session_b = _session(aconn, r)
    listener_b = listen(session_b)
    _emit(aconn, r, sbx_a, 2)
    listener_b.assert_quiet(0.8)
    _emit(aconn, r, sbx_b, 1)
    assert listener_b.next_event()[1]["sandbox_id"] == str(sbx_b)


def test_stream_ends_once_its_sandbox_expires(
    aconn: psycopg.Connection, r: redis.Redis, listen: Listen, base_url: str
) -> None:
    """DV-073: the browser's reconnect then gets the no-session 404 and calls POST /session."""
    sbx, session = _session(aconn, r)
    listener = listen(session)
    assert listener.next()[0] == "comment"  # heartbeats while the sandbox is live
    aconn.execute("UPDATE sandboxes SET expires_at = now() WHERE sandbox_id = %s", (sbx,))
    kinds = []
    while not kinds or kinds[-1] != "end":
        kinds.append(listener.next()[0])
    assert set(kinds) <= {"comment", "end"}
    with httpx2.Client(base_url=base_url, timeout=WAIT) as client:
        response = client.get(EVENTS_PATH, headers={"Cookie": f"dv_session={session}"})
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"


def test_parse_event_id() -> None:
    assert parse_event_id("5-0") == 5
    assert parse_event_id("12") == 12
    assert parse_event_id(" 7-0 ") == 7
    assert parse_event_id(None) is None
    for bad in ("", "5-1", "abc", "-3", "5-0-0"):
        assert parse_event_id(bad) is None
