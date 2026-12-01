"""DV-078: Hindsight stays visible (DESIGN-BRIEF). Done when: a recall-found ghost shows the match
line; a fallback ghost says so; the belief block appears after consolidation.

The backend half: every ghost stores and emits how its target was found (``candidate_source``,
``candidate_matches``), ``GET /graph`` serves it, and a ready evidence row keeps Hindsight's
current belief (the consolidated observation text) for ``GET /decisions/{id}``. The UI half is
``web/components/hindsight/hindsight.test.tsx``.

Real Postgres; Hindsight faked at the ``MemoryLayer`` protocol.
"""

from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from scenarios.review_tools import CONFIG, event_counter, events_after, golden_ghost, seeded
from test_evidence import Queue, seed_memory, watch_until_done

from dv_api import ghosts
from dv_api.candidates import CandidateSet, ResolvedCandidate
from dv_api.evidence import retain_version
from dv_api.graph import decision_detail, graph_snapshot
from dv_api.review import approve_ghost

REVISE = ghosts.Proposal("revision", "Launch moved to May.", 0.8, target_decision_id="D-004")


def _candidates(source: str) -> CandidateSet:
    return CandidateSet(
        source,  # type: ignore[arg-type]
        (
            ResolvedCandidate("D-004", "Public launch date", "product", "t", 3, 1),
            ResolvedCandidate("D-008", "Pricing", "finance", "t", 1, 2),
        ),
    )


def _message(conn: psycopg.Connection, sandbox: UUID) -> UUID:
    row = conn.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
        " VALUES (%s, 'sim', 'visitor', 'x', 'external', %s) RETURNING message_id",
        (sandbox, uuid4()),
    ).fetchone()
    assert row is not None
    return row[0]


def _proposed(conn: psycopg.Connection, sandbox: UUID, source: str) -> dict[str, Any]:
    before = event_counter(conn, sandbox)
    gid = ghosts.create_ghost(
        conn,
        sandbox,
        _message(conn, sandbox),
        REVISE,
        ttl_seconds=600,
        transaction_id=uuid4(),
        candidates=_candidates(source),
    )
    conn.commit()
    events = [e for e in events_after(conn, sandbox, before) if e["type"] == "ghost.proposed"]
    assert [e["payload"]["ghost_id"] for e in events] == [gid]  # schema-checked by events_after
    return events[0]["payload"]


MATCHES = [
    {"decision_id": "D-004", "rank": 1, "current_version": 3},
    {"decision_id": "D-008", "rank": 2, "current_version": 1},
]


@pytest.mark.parametrize("source", ["recall", "all_active"])
def test_ghost_stores_and_emits_how_its_target_was_found(
    conn: psycopg.Connection, source: str
) -> None:
    sandbox = seeded(conn)
    payload = _proposed(conn, sandbox, source)
    assert (payload["candidate_source"], payload["candidate_matches"]) == (source, MATCHES)

    served = {g.ghost_id: g for g in graph_snapshot(conn, sandbox).ghosts}[payload["ghost_id"]]
    assert served.candidate_source == source
    assert [m.model_dump(exclude_none=True) for m in served.candidate_matches or []] == MATCHES


def test_competing_event_keeps_the_candidate_fields(conn: psycopg.Connection) -> None:
    sandbox = seeded(conn)
    first = _proposed(conn, sandbox, "recall")
    before = event_counter(conn, sandbox)
    _proposed(conn, sandbox, "all_active")
    competing = {
        e["payload"]["ghost_id"]: e["payload"]
        for e in events_after(conn, sandbox, before)
        if e["type"] == "ghost.competing"
    }
    assert competing[first["ghost_id"]]["candidate_source"] == "recall"


def test_belief_appears_after_consolidation(conn: psycopg.Connection) -> None:
    sandbox = seeded(conn)
    ghost, _ = golden_ghost(conn, sandbox, "G01")
    outcome = approve_ghost(conn, sandbox, ghost, transaction_id=uuid4(), actor_id="visitor")
    assert (outcome.decision_id, outcome.version) == ("D-004", 4)

    def newest() -> Any:  # noqa: ANN401
        detail = decision_detail(conn, sandbox, "D-004")
        conn.commit()
        assert detail is not None
        return detail.evidence[0]

    gathering = newest()
    assert (gathering.version, gathering.status, gathering.observation) == (4, "gathering", None)

    memory, q = seed_memory(consolidation_polls=1), Queue()
    assert retain_version(conn, memory, CONFIG, sandbox, "D-004", 4, schedule=q) == "retained"
    assert watch_until_done(conn, memory, (sandbox, "D-004", 4), q)[-1] == "ready"

    ready = newest()
    assert (ready.version, ready.status) == (4, "ready")
    assert ready.observation is not None and ready.observation.startswith("[D-004 v4]")
