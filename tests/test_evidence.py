"""Evidence worker (DV-066): ``dv.retain_version``, ``dv.watch_evidence``, reconciliation and
``evidence.ready``. Done when: evidence moves gathering -> ready; failure -> unavailable.

Real Postgres; Hindsight faked at the ``MemoryLayer`` protocol (``InMemoryMemoryLayer``) with the
seed bank built from ``seed.json`` as the seed bank builder does it.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from scenarios.review_tools import (
    CONFIG,
    SEED,
    SEED_MOMENT,
    event_counter,
    events_after,
    golden_ghost,
    seeded,
)

from dv_api import evidence
from dv_api.evidence import (
    RESUME_TASK_NAME,
    WATCH_TASK_NAME,
    reconcile,
    resume_evidence,
    retain_version,
    watch_evidence,
)
from dv_api.memory import (
    BankConfig,
    Evidence,
    InMemoryMemoryLayer,
    ObservationState,
    Quote,
)
from dv_api.review import RETAIN_TASK_NAME, approve_ghost
from dv_api.seed import SEED_BANK_ID
from dv_api.seed_bank import seed_versions
from dv_api.worker import app as worker_app

GIVE_UP = CONFIG.hindsight.consolidation.give_up_seconds
POLL = CONFIG.hindsight.consolidation.poll_interval_seconds


class Queue:
    """Records scheduled tasks instead of sending them to Celery."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, list[Any], float]] = []

    def __call__(self, name: str, args: list[Any], countdown: float) -> None:
        self.sent.append((name, args, countdown))


def seed_memory(**kw: Any) -> InMemoryMemoryLayer:  # noqa: ANN401
    memory = InMemoryMemoryLayer(**kw)
    memory.create_bank(SEED_BANK_ID, BankConfig())
    polls = memory.consolidation_polls
    memory.consolidation_polls = 0
    for v in seed_versions(SEED, SEED_MOMENT):
        memory.retain_version(SEED_BANK_ID, v)
    memory.consolidation_polls = polls
    return memory


@pytest.fixture
def approved(conn: psycopg.Connection) -> tuple[UUID, str, int, UUID]:
    """The seed sandbox with G01 approved: D-004 v4 in ``gathering``. Returns its message too."""
    sandbox = seeded(conn)
    ghost, message_id = golden_ghost(conn, sandbox, "G01")
    outcome = approve_ghost(conn, sandbox, ghost, transaction_id=uuid4(), actor_id="visitor")
    assert (outcome.result, outcome.decision_id, outcome.version) == ("applied", "D-004", 4)
    return sandbox, "D-004", 4, message_id


def row(conn: psycopg.Connection, sandbox: UUID, did: str, version: int) -> tuple[Any, ...]:
    r = conn.execute(
        "SELECT status::text, reconciled, quotes, history, hindsight_memory_id, attempts"
        " FROM decision_evidence WHERE sandbox_id = %s AND decision_id = %s AND version = %s",
        (sandbox, did, version),
    ).fetchone()
    conn.commit()
    assert r is not None
    return r


def watch_until_done(
    conn: psycopg.Connection, memory: InMemoryMemoryLayer, args: tuple[UUID, str, int], q: Queue
) -> list[str]:
    """Run the scheduled watch chain to its end; returns each check's status."""
    statuses = []
    while q.sent and q.sent[-1][0] == WATCH_TASK_NAME:
        _, (_, _, _, errors), countdown = q.sent.pop()
        assert countdown == POLL
        out = watch_evidence(conn, memory, CONFIG, *args, errors=errors, schedule=q)
        statuses.append(out.status)
    return statuses


def test_gathering_to_ready_with_quotes_and_event(
    conn: psycopg.Connection, approved: tuple[UUID, str, int, UUID]
) -> None:
    sandbox, did, version, message_id = approved
    assert row(conn, sandbox, did, version)[0] == "gathering"
    memory, q = seed_memory(consolidation_polls=2), Queue()
    before = event_counter(conn, sandbox)

    assert retain_version(conn, memory, CONFIG, sandbox, did, version, schedule=q) == "retained"
    assert q.sent == [(WATCH_TASK_NAME, [str(sandbox), did, version, 0], POLL)]
    status, _, _, _, memory_id, attempts = row(conn, sandbox, did, version)
    assert (status, memory_id, attempts) == ("gathering", "[D-004 v4]", 1)
    # retained once: a duplicate task does nothing
    assert retain_version(conn, memory, CONFIG, sandbox, did, version, schedule=q) == "skipped"

    assert watch_until_done(conn, memory, (sandbox, did, version), q) == [
        "gathering",
        "gathering",
        "ready",
    ]
    status, reconciled, quotes, history, _, _ = row(conn, sandbox, did, version)
    assert (status, reconciled) == ("ready", True)
    assert {"text": quotes[-1]["text"], "source_message_id": str(message_id)} == quotes[-1]
    assert history and history[-1]["text"].startswith("[D-004 v3]")

    events = [e for e in events_after(conn, sandbox, before) if e["type"] == "evidence.ready"]
    assert len(events) == 1  # schema-checked by events_after
    assert events[0]["origin"] == "system"
    assert events[0]["payload"] == {
        "decision_id": did,
        "version": version,
        "quotes": quotes,
        "reconciled": True,
    }
    # the retain is charged to the ledger at the measured estimate
    assert conn.execute(
        "SELECT count(*) FROM usage_ledger WHERE kind = 'hindsight_retain' AND sandbox_id = %s",
        (sandbox,),
    ).fetchone() == (1,)
    conn.commit()
    # a late duplicate watch neither rewrites nor re-emits
    out = watch_evidence(conn, memory, CONFIG, sandbox, did, version, schedule=q)
    assert out.status == "skipped" and event_counter(conn, sandbox) == events[0]["version_counter"]


def test_lost_marker_is_ready_but_not_reconciled(
    conn: psycopg.Connection, approved: tuple[UUID, str, int, UUID]
) -> None:
    """Issue #27: consolidation finished without folding v4 in -> ready, reconciled = false."""
    sandbox, did, version, _ = approved
    memory, q = seed_memory(), Queue()
    memory.lose_markers = True
    retain_version(conn, memory, CONFIG, sandbox, did, version, schedule=q)
    assert watch_until_done(conn, memory, (sandbox, did, version), q) == ["ready"]
    assert row(conn, sandbox, did, version)[:2] == ("ready", False)
    flags = conn.execute("SELECT count(*) FROM decision_evidence WHERE reconciled = false")
    assert flags.fetchone() == (1,)  # what /health reports as reconciliation_flags


def test_watch_gives_up_into_unavailable(
    conn: psycopg.Connection, approved: tuple[UUID, str, int, UUID]
) -> None:
    sandbox, did, version, _ = approved
    memory, q = seed_memory(), Queue()
    memory.stall = True  # consolidation never finishes
    before = event_counter(conn, sandbox)
    retain_version(conn, memory, CONFIG, sandbox, did, version, schedule=q)
    q.sent.pop()
    assert watch_evidence(conn, memory, CONFIG, sandbox, did, version, schedule=q).status == (
        "gathering"
    )
    # give_up_seconds after the retain
    conn.execute(
        "UPDATE decision_evidence SET updated_at = now() - %s * interval '1 second'"
        " WHERE sandbox_id = %s AND decision_id = %s",
        (GIVE_UP, sandbox, did),
    )
    conn.commit()
    out = watch_evidence(conn, memory, CONFIG, sandbox, did, version, schedule=q)
    assert out.status == "unavailable"
    assert row(conn, sandbox, did, version)[0] == "unavailable"
    events = [e for e in events_after(conn, sandbox, before) if e["type"].startswith("evidence.")]
    assert [(e["type"], e["payload"]) for e in events] == [
        ("evidence.unavailable", {"decision_id": did, "version": version})
    ]
    assert out.event_seq == events[0]["version_counter"]
    # a late duplicate watch neither rewrites nor re-emits
    again = watch_evidence(conn, memory, CONFIG, sandbox, did, version, schedule=q)
    assert again.status == "skipped" and event_counter(conn, sandbox) == out.event_seq


def test_memory_layer_errors_twice_make_it_unavailable(
    conn: psycopg.Connection, approved: tuple[UUID, str, int, UUID]
) -> None:
    sandbox, did, version, _ = approved
    memory, q = seed_memory(consolidation_polls=1), Queue()
    before = event_counter(conn, sandbox)
    retain_version(conn, memory, CONFIG, sandbox, did, version, schedule=q)
    memory.fail = "unreachable"
    assert watch_until_done(conn, memory, (sandbox, did, version), q) == [
        "gathering",
        "unavailable",
    ]
    assert row(conn, sandbox, did, version)[0] == "unavailable"
    types = [e["type"] for e in events_after(conn, sandbox, before)]
    assert types.count("evidence.unavailable") == 1 and "evidence.ready" not in types


def test_retain_failure_retries_once_then_unavailable(
    conn: psycopg.Connection, approved: tuple[UUID, str, int, UUID]
) -> None:
    sandbox, did, version, _ = approved
    memory, q = seed_memory(), Queue()
    memory.fail = "timeout"
    args = [str(sandbox), did, version]
    before = event_counter(conn, sandbox)
    assert retain_version(conn, memory, CONFIG, sandbox, did, version, schedule=q) == "retry"
    assert q.sent == [(RETAIN_TASK_NAME, args, POLL)]
    assert row(conn, sandbox, did, version)[0::5] == ("gathering", 1)
    assert retain_version(conn, memory, CONFIG, sandbox, did, version, schedule=q) == "unavailable"
    assert row(conn, sandbox, did, version)[0::5] == ("unavailable", 2)
    assert len(q.sent) == 1  # no further retry
    events = [e for e in events_after(conn, sandbox, before) if e["type"].startswith("evidence.")]
    assert [(e["type"], e["payload"]) for e in events] == [
        ("evidence.unavailable", {"decision_id": did, "version": version})
    ]


def test_resume_requeues_lost_retains_and_ends_dead_watches(
    conn: psycopg.Connection, approved: tuple[UUID, str, int, UUID]
) -> None:
    sandbox, did, version, _ = approved
    q = Queue()
    # just approved: its retain task may still be queued
    assert resume_evidence(conn, CONFIG, schedule=q).retains == []
    conn.execute("UPDATE decision_evidence SET updated_at = now() - interval '1 minute'")
    conn.commit()
    key = (str(sandbox), did, version)
    assert resume_evidence(conn, CONFIG, schedule=q).retains == [key]
    assert q.sent == [(RETAIN_TASK_NAME, list(key), 0)]

    memory = seed_memory()
    memory.stall = True
    retain_version(conn, memory, CONFIG, sandbox, did, version, schedule=Queue())
    q.sent.clear()
    assert resume_evidence(conn, CONFIG, schedule=q) == evidence.ResumeResult([], [])
    conn.execute(
        "UPDATE decision_evidence SET updated_at = now() - %s * interval '1 second'",
        (GIVE_UP + evidence.WATCH_GRACE_SECONDS + 1,),
    )
    conn.commit()
    assert resume_evidence(conn, CONFIG, schedule=q).watches == [key]
    assert q.sent == [(WATCH_TASK_NAME, [*key, 0], 0)]
    out = watch_evidence(conn, memory, CONFIG, sandbox, did, version, schedule=q)
    assert out.status == "unavailable"


def test_reconcile_signals() -> None:
    at = datetime(2026, 12, 2, tzinfo=UTC)
    ready = Evidence(
        status="ready",
        quotes=[Quote("push it", "m-1")],
        history=[ObservationState("[D-004 v1] old", at)],
        observation_id="o",
        current_text="launch moved",
    )
    assert reconcile(ready, "D-004", 2, "m-1")  # its quote's source
    assert not reconcile(ready, "D-004", 2, "m-2")
    assert reconcile(ready, "D-004", 1, None)  # marker in history
    first = Evidence(status="ready", observation_id="o", current_text="no marker here")
    assert reconcile(first, "D-009", 1, None)  # a first version leaves no history
    assert not reconcile(first, "D-009", 2, None)


def test_task_names_and_beat_schedule() -> None:
    assert RESUME_TASK_NAME == worker_app.EVIDENCE_RESUME_TASK_NAME
    schedule = worker_app.make_app("redis://unused").conf.beat_schedule["resume-evidence"]
    assert schedule == {
        "task": "dv.resume_evidence",
        "schedule": worker_app.EVIDENCE_RESUME_SECONDS,
    }
    from dv_api.worker import tasks

    names = set(tasks.celery_app.tasks)
    assert {"dv.retain_version", "dv.watch_evidence", "dv.resume_evidence"} <= names


def test_celery_tasks_run_end_to_end(
    conn: psycopg.Connection,
    approved: tuple[UUID, str, int, UUID],
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dv_api.worker import tasks
    from dv_api.worker.process import WorkerDeps

    sandbox, did, version, _ = approved
    monkeypatch.setenv("DATABASE_URL", db_url)
    memory = seed_memory()
    monkeypatch.setattr(
        tasks, "worker_deps", lambda: WorkerDeps(config=CONFIG, memory=memory, client=None)
    )
    sent: list[tuple[str, list[Any]]] = []
    monkeypatch.setattr(
        tasks.celery_app, "send_task", lambda name, args, countdown=None: sent.append((name, args))
    )
    assert tasks.retain_version_task.apply(args=[str(sandbox), did, version]).get() == "retained"
    assert sent == [(WATCH_TASK_NAME, [str(sandbox), did, version, 0])]
    assert tasks.watch_evidence_task.apply(args=sent[0][1]).get() == "ready"
    assert row(conn, sandbox, did, version)[:2] == ("ready", True)
    assert tasks.resume_evidence_task.apply().get() == 0
