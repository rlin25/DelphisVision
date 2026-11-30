"""Outbox writer, publisher and sweeper (DV-023), including scenario S16 (outbox crash recovery).

Runs against the real Postgres and Redis that ``make test`` provides. The "API process" in S16 is a
real child process killed with SIGKILL at the crash point, not a simulated exception.
"""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import psycopg
import pytest
import redis

from dv_api import outbox
from dv_api.db.migrate import migrate

REPO = Path(__file__).resolve().parent.parent
CONFIG = (REPO / "contracts" / "config.yaml").read_text(encoding="utf-8")


def _config_number(name: str) -> float:
    match = re.search(rf"^\s+{name}:\s*([0-9.]+)", CONFIG, re.MULTILINE)
    assert match, name
    return float(match.group(1))


OUTBOX_SWEEP_SECONDS = _config_number("outbox_sweep_seconds")


@pytest.fixture
def r() -> Iterator[redis.Redis]:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL not set; run `make test` for Redis tests")
    client = redis.Redis.from_url(url)
    yield client
    client.close()


@pytest.fixture
def db(db_url: str) -> str:
    with psycopg.connect(db_url) as c:
        migrate(c)
    return db_url


@pytest.fixture
def aconn(db: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(db, autocommit=True) as c:
        yield c


def _sandbox(conn: psycopg.Connection, r: redis.Redis) -> uuid.UUID:
    sbx = uuid.uuid4()
    with conn.transaction():
        conn.execute(
            "INSERT INTO sandboxes (sandbox_id, kind, state, bank_id)"
            " VALUES (%s, 'slack', 'ready', %s)",
            (sbx, f"test-{sbx}"),
        )
    r.delete(outbox.stream_key(sbx))
    return sbx


def _event(conn: psycopg.Connection, sbx: uuid.UUID, n: int = 1) -> list[int]:
    with conn.transaction():
        return [
            outbox.write_event(
                conn,
                sbx,
                "usage.updated",
                transaction_id=uuid.uuid4(),
                origin="system",
                payload={"n": i},
            )
            for i in range(n)
        ]


def _stream(r: redis.Redis, sbx: uuid.UUID) -> list[dict[str, Any]]:
    entries = r.xrange(outbox.stream_key(sbx))
    out = []
    for entry_id, fields in entries:
        envelope = json.loads(fields[b"data"])
        assert envelope["event_id"] == entry_id.decode()
        out.append(envelope)
    return out


def _unpublished(conn: psycopg.Connection, sbx: uuid.UUID) -> int:
    row = conn.execute(
        "SELECT count(*) FROM event_log WHERE sandbox_id = %s AND published_at IS NULL", (sbx,)
    ).fetchone()
    assert row is not None
    return int(row[0])


# --- drift against the contracts ---------------------------------------------------------------


def test_event_types_match_events_schema() -> None:
    schema = json.loads((REPO / "contracts" / "events.schema.json").read_text(encoding="utf-8"))
    assert outbox.EVENT_TYPES == set(schema["properties"]["type"]["enum"])
    assert outbox.ORIGINS == set(schema["properties"]["origin"]["enum"])


def test_defaults_match_config_yaml() -> None:
    assert outbox.DEFAULT_SWEEP_SECONDS == OUTBOX_SWEEP_SECONDS
    assert outbox.DEFAULT_STREAM_MAXLEN == _config_number("stream_maxlen")


# --- writer ------------------------------------------------------------------------------------


def test_write_event_assigns_gap_free_seq_and_rolls_back_with_the_change(
    aconn: psycopg.Connection, r: redis.Redis
) -> None:
    sbx = _sandbox(aconn, r)
    assert _event(aconn, sbx, 3) == [1, 2, 3]

    with pytest.raises(RuntimeError), aconn.transaction():
        outbox.write_event(
            aconn, sbx, "usage.updated", transaction_id=uuid.uuid4(), origin="system", payload={}
        )
        raise RuntimeError("change failed")

    assert _event(aconn, sbx) == [4]  # the rolled-back event consumed no seq
    row = aconn.execute(
        "SELECT event_counter FROM sandboxes WHERE sandbox_id = %s", (sbx,)
    ).fetchone()
    assert row == (4,)


def test_write_event_rejects_unknown_type_origin_and_sandbox(aconn: psycopg.Connection) -> None:
    txn = uuid.uuid4()
    with pytest.raises(ValueError):
        outbox.write_event(
            aconn, uuid.uuid4(), "nope", transaction_id=txn, origin="system", payload={}
        )
    with pytest.raises(ValueError):
        outbox.write_event(
            aconn, uuid.uuid4(), "usage.updated", transaction_id=txn, origin="bot", payload={}
        )
    with pytest.raises(LookupError):
        outbox.write_event(
            aconn, uuid.uuid4(), "usage.updated", transaction_id=txn, origin="system", payload={}
        )


# --- publisher ---------------------------------------------------------------------------------


def test_publish_appends_envelopes_in_seq_order_and_marks_rows(
    aconn: psycopg.Connection, r: redis.Redis
) -> None:
    sbx = _sandbox(aconn, r)
    txn = uuid.uuid4()
    with aconn.transaction():
        outbox.write_event(
            aconn,
            sbx,
            "decision.revised",
            transaction_id=txn,
            origin="external",
            payload={"decision_id": "D-004", "version": 4},
            caused_by_visitor=True,
        )
    _event(aconn, sbx, 2)

    assert outbox.publish_sandbox(aconn, r, sbx) == 3
    assert outbox.publish_sandbox(aconn, r, sbx) == 0

    events = _stream(r, sbx)
    assert [e["version_counter"] for e in events] == [1, 2, 3]
    assert [e["event_id"] for e in events] == ["1-0", "2-0", "3-0"]
    first = events[0]
    assert first["sandbox_id"] == str(sbx)
    assert first["type"] == "decision.revised"
    assert first["origin"] == "external"
    assert first["transaction_id"] == str(txn)
    assert first["caused_by_visitor"] is True
    assert first["payload"] == {"decision_id": "D-004", "version": 4}

    rows = aconn.execute(
        "SELECT seq, stream_id FROM event_log WHERE sandbox_id = %s AND published_at IS NOT NULL"
        " ORDER BY seq",
        (sbx,),
    ).fetchall()
    assert rows == [(1, "1-0"), (2, "2-0"), (3, "3-0")]


def test_concurrent_publishers_add_each_event_once(db: str, r: redis.Redis) -> None:
    with psycopg.connect(db, autocommit=True) as c:
        sbx = _sandbox(c, r)
        _event(c, sbx, 20)

    def publish() -> int:
        with psycopg.connect(db, autocommit=True) as c:
            return outbox.publish_sandbox(c, r, sbx)

    with ThreadPoolExecutor(4) as pool:
        published = list(pool.map(lambda _: publish(), range(4)))

    assert sum(published) == 20
    assert [e["version_counter"] for e in _stream(r, sbx)] == list(range(1, 21))


def test_redis_failure_leaves_rows_unpublished(aconn: psycopg.Connection, r: redis.Redis) -> None:
    sbx = _sandbox(aconn, r)
    _event(aconn, sbx, 2)
    dead = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)
    with pytest.raises(redis.ConnectionError):
        outbox.publish_sandbox(aconn, dead, sbx)
    assert _unpublished(aconn, sbx) == 2
    assert outbox.sweep(aconn, r) >= 2
    assert _unpublished(aconn, sbx) == 0


def test_publish_refuses_to_run_inside_an_open_transaction(
    db: str, aconn: psycopg.Connection, r: redis.Redis
) -> None:
    sbx = _sandbox(aconn, r)
    # A default (non-autocommit) connection: any earlier statement leaves a transaction open.
    with psycopg.connect(db) as c:
        c.execute("SELECT 1")
        _event(c, sbx)
        with pytest.raises(RuntimeError, match="open transaction"):
            outbox.publish_sandbox(c, r, sbx)
        c.rollback()
    assert _stream(r, sbx) == []  # the uncommitted event never reached clients

    # The rolled-back seq is reused, so a leaked entry would have swallowed this committed event.
    assert _event(aconn, sbx) == [1]
    assert outbox.publish_sandbox(aconn, r, sbx) == 1
    assert [e["version_counter"] for e in _stream(r, sbx)] == [1]


def test_unresponsive_redis_does_not_hold_the_publish_lock(
    db: str, aconn: psycopg.Connection, r: redis.Redis
) -> None:
    sbx = _sandbox(aconn, r)
    _event(aconn, sbx)
    # Accepts connections (in the listen backlog) but never answers, like a stalled Redis.
    with socket.create_server(("127.0.0.1", 0)) as stalled:
        client = outbox.redis_client(f"redis://127.0.0.1:{stalled.getsockname()[1]}/0")

        def publish() -> None:
            with psycopg.connect(db, autocommit=True) as c, pytest.raises(redis.TimeoutError):
                outbox.publish_sandbox(c, client, sbx)

        publisher = threading.Thread(target=publish, daemon=True)
        publisher.start()
        publisher.join(timeout=OUTBOX_SWEEP_SECONDS * 2)
        hung = publisher.is_alive()
    client.close()
    publisher.join(timeout=5)  # closing the listener frees a hung publisher, so cleanup can run
    assert not hung
    assert outbox.publish_sandbox(aconn, r, sbx) == 1


def test_stream_is_trimmed_to_about_maxlen(aconn: psycopg.Connection, r: redis.Redis) -> None:
    sbx = _sandbox(aconn, r)
    _event(aconn, sbx, 300)
    outbox.publish_sandbox(aconn, r, sbx, maxlen=50)
    length = r.xlen(outbox.stream_key(sbx))
    assert 50 <= length < 300


def test_sweep_publishes_every_sandbox(aconn: psycopg.Connection, r: redis.Redis) -> None:
    a, b = _sandbox(aconn, r), _sandbox(aconn, r)
    _event(aconn, a, 2)
    _event(aconn, b, 1)
    assert outbox.sweep(aconn, r) == 3
    assert len(_stream(r, a)) == 2
    assert len(_stream(r, b)) == 1


# --- S16: outbox crash recovery ----------------------------------------------------------------

# The child stands in for the API process. It runs an approve-shaped transaction (version bump plus
# its outbox row in one commit), then dies by SIGKILL at the requested crash point.
_CHILD = textwrap.dedent(
    """
    import os, signal, sys, uuid
    import psycopg, redis
    from dv_api import outbox

    db, rurl, sbx, crash = sys.argv[1:5]
    with psycopg.connect(db, autocommit=True) as conn:
        with conn.transaction():
            conn.execute(
                "UPDATE sandboxes SET decision_seq = decision_seq + 1 WHERE sandbox_id = %s", (sbx,)
            )
            outbox.write_event(
                conn, sbx, "decision.revised", transaction_id=uuid.uuid4(), origin="external",
                payload={"decision_id": "D-004", "version": 4}, caused_by_visitor=True,
            )
        if crash == "after_commit":
            os.kill(os.getpid(), signal.SIGKILL)
        r = redis.Redis.from_url(rurl)
        real_xadd = r.xadd
        def xadd_then_die(*args, **kwargs):
            real_xadd(*args, **kwargs)
            os.kill(os.getpid(), signal.SIGKILL)
        r.xadd = xadd_then_die
        outbox.publish_sandbox(conn, r, sbx)
    """
)


def _crash_api(db: str, sbx: uuid.UUID, crash: str) -> None:
    env = {**os.environ, "PYTHONPATH": str(REPO / "api")}
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, db, os.environ["REDIS_URL"], str(sbx), crash],
        env=env,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == -signal.SIGKILL, proc.stderr.decode()


@pytest.mark.parametrize("crash", ["after_commit", "after_xadd"])
def test_s16_outbox_crash_recovery(db: str, r: redis.Redis, crash: str) -> None:
    with psycopg.connect(db, autocommit=True) as c:
        sbx = _sandbox(c, r)

    # A client is already reading the stream before the crash (as an SSE connection would).
    seen: list[dict[str, Any]] = []
    client_stop = threading.Event()

    def client() -> None:
        last = "0-0"
        reader = redis.Redis.from_url(os.environ["REDIS_URL"])
        while not client_stop.is_set():
            for _key, entries in reader.xread({outbox.stream_key(sbx): last}, block=100) or []:
                for entry_id, fields in entries:
                    seen.append(json.loads(fields[b"data"]))
                    last = entry_id
        reader.close()

    reader_thread = threading.Thread(target=client)
    reader_thread.start()

    _crash_api(db, sbx, crash)

    with psycopg.connect(db, autocommit=True) as c:
        committed = c.execute(
            "SELECT decision_seq, event_counter FROM sandboxes WHERE sandbox_id = %s", (sbx,)
        ).fetchone()
        assert committed == (1, 1)  # the change and its event both committed
        assert _unpublished(c, sbx) == 1  # and the event was never marked published

    # Restart: the sweeper comes up and must deliver within outbox_sweep_seconds.
    stop = threading.Event()
    restarted = time.monotonic()
    sweeper = threading.Thread(
        target=outbox.run_sweeper,
        args=(outbox.SweeperSettings(database_url=db, interval_seconds=OUTBOX_SWEEP_SECONDS), stop),
    )
    sweeper.start()
    try:
        with psycopg.connect(db, autocommit=True) as c:
            while _unpublished(c, sbx) and time.monotonic() - restarted < OUTBOX_SWEEP_SECONDS:
                time.sleep(0.05)
            assert _unpublished(c, sbx) == 0
        # Let a second sweep pass to show nothing is republished.
        time.sleep(OUTBOX_SWEEP_SECONDS + 0.5)
    finally:
        stop.set()
        sweeper.join(timeout=10)
        client_stop.set()
        reader_thread.join(timeout=10)

    stream = _stream(r, sbx)
    assert [e["version_counter"] for e in stream] == [1]  # reached the stream once
    assert [e["version_counter"] for e in seen] == [1]  # the client saw it once
    assert seen[0]["type"] == "decision.revised"
    assert seen[0]["caused_by_visitor"] is True
