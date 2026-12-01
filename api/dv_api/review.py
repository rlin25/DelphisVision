"""Review actions: the approve transaction (DV-041).

Contract: ``contracts/ghost-state-machine.md`` sections 2 and 3, ``review_actions`` /
``decisions`` / ``decision_versions`` / ``decision_evidence`` of ``schema.sql``, and the
``decision.*`` / ``ghost.rejected`` / ``ghost.expired`` payloads of ``events.schema.json``.

:func:`approve_ghost` runs the whole section 3 transaction on its own (the caller's connection
must be idle) and, after commit only, publishes the sandbox's events and enqueues
``dv.retain_version`` for the new version. The review endpoint (DV-043) and the Slack
interactivity handler (DV-050) both call it.

Locks, always in this order: the ghost row, then the target decision row (revision and
cancellation only), then the sandbox row (``decision_seq`` for a new decision, and
``next_event_seq`` through :func:`dv_api.outbox.write_event`). Ghost rows are locked
``FOR NO KEY UPDATE``: the ``review_actions`` insert takes ``FOR KEY SHARE`` on the ghost through
its foreign key, and ``FOR UPDATE`` would conflict with another review's key-share lock, so two
simultaneous reviews of one ghost would deadlock. Competing losers are locked with
``SKIP LOCKED``: a competitor that is itself mid-approve holds its own row and is waiting on the
decision row we hold, so waiting for it would deadlock. It is left alone and, once we commit, its
own version check fails and it resolves itself as ``lost_to_competing`` (scenario S04).

Steps 1 and 2 (the idempotency insert and the ghost lock with its status and expiry checks) are
DV-042's :func:`dv_api.ghost_lifecycle.claim_review`, shared with reject. Idempotency: the first
statement inserts the ``review_actions`` row keyed on ``(sandbox_id, transaction_id)``. A repeat
of the same ``transaction_id`` finds that row (waiting for the first to commit if it is still
running) and gets the first result back unchanged, with ``duplicate`` set; nothing else is
written and nothing is published or enqueued again.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import psycopg
import redis
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from dv_api import ghost_lifecycle, ghosts
from dv_api.ghost_lifecycle import GhostNotFound
from dv_api.outbox import publish_sandbox, write_event

log = logging.getLogger(__name__)

# openapi.yaml ReviewResult.result (``duplicate`` is never stored: a repeat returns the first).
ReviewResultT = Literal[
    "applied", "rejected", "conflict", "expired", "target_moved", "lost_to_competing", "duplicate"
]
Source = Literal["sim", "slack"]
ResolveReason = Literal["rejected", "expired_never_reviewed", "lost_to_competing", "target_moved"]

# Results that changed what the visitor asked for; everything else is a 409.
OK_RESULTS = frozenset({"applied", "rejected"})

# When the classifier left a new decision's team null and the author is not a known person.
DEFAULT_TEAM = "product"

RETAIN_TASK_NAME = "dv.retain_version"  # (sandbox_id, decision_id, version); built by DV-066

RetainEnqueuer = Callable[[UUID, str, int], None]
PromptSyncEnqueuer = Callable[[str], None]  # dv.slack_sync_prompt(ghost_id)


@dataclass(frozen=True)
class ReviewOutcome:
    """What a review action did. ``body()`` is the ``ReviewResult`` of openapi.yaml."""

    sandbox_id: UUID
    ghost_id: str
    result: str
    decision_id: str | None = None
    version: int | None = None
    duplicate: bool = False  # a repeated transaction_id: this is the first call's result
    resolved: tuple[str, ...] = ()  # ghosts this call moved out of pending (for prompt syncs)

    @property
    def ok(self) -> bool:
        return self.result in OK_RESULTS

    @property
    def http_status(self) -> int:
        return 200 if self.ok else 409

    def body(self) -> dict[str, Any]:
        return {
            "ghost_id": self.ghost_id,
            "result": self.result,
            "decision_id": self.decision_id,
            "version": self.version,
        }


def enqueue_retain_version(sandbox_id: UUID, decision_id: str, version: int) -> None:
    """Queue ``dv.retain_version`` by name on the Celery broker (registered by DV-066)."""
    from dv_api.worker.app import celery_app  # deferred: the broker URL is read at import

    celery_app.send_task(RETAIN_TASK_NAME, args=[str(sandbox_id), decision_id, version])


def enqueue_slack_prompt_sync(ghost_id: str) -> None:
    """Queue ``dv.slack_sync_prompt(ghost_id)`` so a Slack review prompt shows the outcome now."""
    from dv_api.slack_prompts import SYNC_TASK_NAME
    from dv_api.worker.app import celery_app

    celery_app.send_task(SYNC_TASK_NAME, args=[ghost_id])


def caused_by_visitor(origin: str, source: str) -> bool:
    """``event_log.caused_by_visitor`` (section 3 step 5): the sim visitor's own action."""
    return origin == "external" and source == "sim"


# ------------------------------------------------------------------------- shared review steps


def require_idle(conn: psycopg.Connection) -> None:
    if conn.info.transaction_status in (TransactionStatus.INTRANS, TransactionStatus.INERROR):
        raise RuntimeError("review actions run their own transaction; commit first")


def stored_result(
    conn: psycopg.Connection, sandbox_id: UUID, transaction_id: UUID
) -> ReviewOutcome | None:
    """The first result recorded for ``transaction_id`` (approve or reject), as an outcome."""
    row = conn.execute(
        "SELECT a.ghost_id, a.action, a.result, g.status::text, v.decision_id, v.version"
        " FROM review_actions a JOIN ghosts g ON g.ghost_id = a.ghost_id"
        " LEFT JOIN decision_versions v ON v.sandbox_id = a.sandbox_id AND v.ghost_id = a.ghost_id"
        "  AND a.action = 'approve' AND a.result = 'applied'"
        " WHERE a.sandbox_id = %s AND a.transaction_id = %s",
        (sandbox_id, transaction_id),
    ).fetchone()
    if row is None:
        return None
    ghost_id, action, result, status, decision_id, version = row
    if action == "reject" and result == "applied":
        result = "rejected"
    elif result == "conflict":
        result = terminal_result(status)
    return ReviewOutcome(sandbox_id, ghost_id, result, decision_id, version, duplicate=True)


def load_ghost(conn: psycopg.Connection, sandbox_id: UUID, ghost_id: str) -> dict[str, Any]:
    """The ghost row (already locked by ``claim_review``) with its message's author and text."""
    with conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            "SELECT g.ghost_id, g.kind::text, g.target_decision_id, g.base_version, g.message_id,"
            " g.proposed_text, g.proposed_title, g.proposed_team::text, g.confidence,"
            " m.author_id, m.text AS message_text"
            " FROM ghosts g JOIN messages m ON m.message_id = g.message_id"
            " WHERE g.sandbox_id = %s AND g.ghost_id = %s",
            (sandbox_id, ghost_id),
        ).fetchone()
    if row is None:  # claim_review checked it; ghosts are only removed with their sandbox
        raise GhostNotFound(ghost_id)
    return row


def ended_early(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    transaction_id: UUID,
    done: ghost_lifecycle.ReviewOutcome,
) -> ReviewOutcome:
    """A review ``claim_review`` (or ``reject_ghost``) finished, in ``ReviewResult`` terms."""
    if done.duplicate:
        stored = stored_result(conn, sandbox_id, transaction_id)
        assert stored is not None, "a duplicate always has its review_actions row"
        return stored
    if done.result == "applied":  # only reject_ghost finishes an applied review
        return ReviewOutcome(sandbox_id, done.ghost_id, "rejected", resolved=(done.ghost_id,))
    if done.result == "expired":  # claim_review expired the ghost just now
        return ReviewOutcome(sandbox_id, done.ghost_id, "expired", resolved=(done.ghost_id,))
    return ReviewOutcome(sandbox_id, done.ghost_id, terminal_result(done.ghost_status))


def terminal_result(status: str) -> str:
    """The 409 result for a ghost that is no longer pending."""
    return status if status in ("expired", "target_moved", "lost_to_competing") else "conflict"


def resolve_ghost(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    ghost: dict[str, Any],
    status: Literal["rejected", "expired", "lost_to_competing", "target_moved"],
    *,
    resolved_by: str,
    transaction_id: UUID,
    origin: str,
    visitor: bool,
) -> None:
    """Move one locked pending ghost to a terminal state, write its ``ghost.rejected`` /
    ``ghost.expired`` event and apply the competing-group shrink rule."""
    target = ghost["target_decision_id"]
    grouped = len(ghosts.pending_group(conn, sandbox_id, target)) >= 2
    conn.execute(
        "UPDATE ghosts SET status = %s, resolved_at = now(), resolved_by = %s"
        " WHERE sandbox_id = %s AND ghost_id = %s",
        (status, resolved_by, sandbox_id, ghost["ghost_id"]),
    )
    reason: ResolveReason = "expired_never_reviewed" if status == "expired" else status
    write_event(
        conn,
        sandbox_id,
        "ghost.expired" if status == "expired" else "ghost.rejected",
        transaction_id=transaction_id,
        origin=origin,
        caused_by_visitor=visitor,
        payload={"ghost_id": ghost["ghost_id"], "reason": reason},
    )
    if grouped:
        ghosts.emit_group_shrink(
            conn, sandbox_id, target, transaction_id=transaction_id, origin=origin
        )


def after_commit(
    conn: psycopg.Connection,
    outcome: ReviewOutcome,
    *,
    redis_client: redis.Redis | None,
    enqueue_retain: RetainEnqueuer | None,
    enqueue_prompt_sync: PromptSyncEnqueuer | None = None,
) -> None:
    """Section 3 "after commit": publish the events, queue the retain, then queue a Slack prompt
    sync for every ghost that left ``pending``. Failures are logged only: the outbox sweeper
    republishes, DV-066's startup task re-enqueues the retain for any ``decision_evidence`` row
    without a ``hindsight_memory_id``, and the Slack beat sweep reconciles prompts."""
    if outcome.duplicate:
        return
    if redis_client is not None:
        try:
            publish_sandbox(conn, redis_client, outcome.sandbox_id)
        except (redis.RedisError, psycopg.Error):
            log.exception("review: publish failed for %s; the sweeper retries", outcome.sandbox_id)
    if (
        enqueue_retain is not None
        and outcome.result == "applied"
        and outcome.decision_id is not None
        and outcome.version is not None
    ):
        try:
            enqueue_retain(outcome.sandbox_id, outcome.decision_id, outcome.version)
        except Exception:
            log.exception("review: %s enqueue failed for %s", RETAIN_TASK_NAME, outcome.ghost_id)
    if enqueue_prompt_sync is not None:
        for resolved in outcome.resolved:
            try:
                enqueue_prompt_sync(resolved)
            except Exception:
                log.exception("review: prompt sync enqueue failed for %s", resolved)


# ------------------------------------------------------------------------------------- approve


def approve_ghost(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    ghost_id: str,
    *,
    transaction_id: UUID,
    actor_id: str,
    origin: str = "external",
    source: Source = "sim",
    redis_client: redis.Redis | None = None,
    enqueue_retain: RetainEnqueuer | None = None,
    enqueue_prompt_sync: PromptSyncEnqueuer | None = None,
) -> ReviewOutcome:
    """Approve a pending ghost: section 3 in one transaction, then publish and retain.

    ``result`` is ``applied`` (with the new ``decision_id`` and ``version``), or a 409 result:
    ``conflict`` (already resolved), ``expired``, ``target_moved`` or ``lost_to_competing``.
    A repeated ``transaction_id`` returns the first result with ``duplicate`` set. Raises
    :class:`GhostNotFound` when the ghost is not in this sandbox. ``conn`` must be idle.
    """
    require_idle(conn)
    visitor = caused_by_visitor(origin, source)
    with conn.transaction():
        claimed = ghost_lifecycle.claim_review(
            conn,
            sandbox_id,
            ghost_id,
            action="approve",
            transaction_id=transaction_id,
            origin=origin,  # type: ignore[arg-type]
            actor_id=actor_id,
        )
        if isinstance(claimed, ghost_lifecycle.ReviewOutcome):
            outcome = ended_early(conn, sandbox_id, transaction_id, claimed)
        else:
            outcome = _approve(
                conn, sandbox_id, ghost_id, transaction_id, actor_id, origin, visitor
            )
            ghost_lifecycle.finish_review(conn, claimed.review_id, outcome.result)  # type: ignore[arg-type]
    after_commit(
        conn,
        outcome,
        redis_client=redis_client,
        enqueue_retain=enqueue_retain,
        enqueue_prompt_sync=enqueue_prompt_sync,
    )
    return outcome


def _approve(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    ghost_id: str,
    transaction_id: UUID,
    actor_id: str,
    origin: str,
    visitor: bool,
) -> ReviewOutcome:
    """Steps 3 to 5 for a ghost ``claim_review`` locked and found pending and unexpired."""
    ghost = load_ghost(conn, sandbox_id, ghost_id)
    resolve: dict[str, Any] = {
        "transaction_id": transaction_id,
        "origin": origin,
        "visitor": visitor,
    }

    if ghost["kind"] == "new_decision":
        decision_id, version, event, payload = _create_decision(conn, sandbox_id, ghost)
    else:
        bumped = _bump_target(conn, sandbox_id, ghost)
        if bumped is None:
            status = _moved_status(conn, sandbox_id, ghost)
            resolve_ghost(conn, sandbox_id, ghost, status, resolved_by="system", **resolve)
            return ReviewOutcome(sandbox_id, ghost_id, status, resolved=(ghost_id,))
        decision_id, version, event, payload = bumped

    conn.execute(
        "UPDATE ghosts SET status = 'approved', resolved_at = now(), resolved_by = %s"
        " WHERE sandbox_id = %s AND ghost_id = %s",
        (actor_id, sandbox_id, ghost_id),
    )
    losers = _resolve_losers(conn, sandbox_id, ghost)
    conn.execute(
        "INSERT INTO decision_evidence (sandbox_id, decision_id, version, status)"
        " VALUES (%s, %s, %s, 'gathering')",
        (sandbox_id, decision_id, version),
    )
    write_event(
        conn,
        sandbox_id,
        event,
        transaction_id=transaction_id,
        origin=origin,
        caused_by_visitor=visitor,
        payload=payload,
    )
    for loser in losers:
        write_event(
            conn,
            sandbox_id,
            "ghost.rejected",
            transaction_id=transaction_id,
            origin=origin,
            caused_by_visitor=visitor,
            payload={"ghost_id": loser, "reason": "lost_to_competing"},
        )
    return ReviewOutcome(
        sandbox_id, ghost_id, "applied", decision_id, version, resolved=(ghost_id, *losers)
    )


def _insert_version(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    ghost: dict[str, Any],
    decision_id: str,
    version: int,
    kind: str,
) -> None:
    conn.execute(
        "INSERT INTO decision_versions (sandbox_id, decision_id, version, kind, text, confidence,"
        " author_id, source_message_id, source_quote, ghost_id)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            sandbox_id,
            decision_id,
            version,
            kind,
            ghost["proposed_text"],
            ghost["confidence"],
            ghost["author_id"],
            ghost["message_id"],
            ghost["message_text"],
            ghost["ghost_id"],
        ),
    )
    # The author joins the decision's people when they are one of the sandbox's people.
    conn.execute(
        "INSERT INTO decision_people (sandbox_id, decision_id, person_id, involvement)"
        " SELECT sandbox_id, %s, person_id, %s FROM people"
        " WHERE sandbox_id = %s AND person_id = %s"
        " ON CONFLICT (sandbox_id, decision_id, person_id) DO NOTHING",
        (decision_id, "owner" if version == 1 else "author", sandbox_id, ghost["author_id"]),
    )


def _bump_target(
    conn: psycopg.Connection, sandbox_id: UUID, ghost: dict[str, Any]
) -> tuple[str, int, str, dict[str, Any]] | None:
    """Section 3a: the optimistic version bump. None when the target moved."""
    cancel = ghost["kind"] == "cancellation"
    target = ghost["target_decision_id"]
    row = conn.execute(
        "UPDATE decisions SET current_version = current_version + 1,"
        " status = CASE WHEN %(cancel)s THEN 'withdrawn'::lineage_status_t ELSE status END,"
        " updated_at = now()"
        " WHERE sandbox_id = %(sbx)s AND decision_id = %(target)s"
        " AND current_version = %(base)s AND status = 'active'"
        " RETURNING current_version",
        {"cancel": cancel, "sbx": sandbox_id, "target": target, "base": ghost["base_version"]},
    ).fetchone()
    if row is None:
        return None
    version = int(row[0])
    _insert_version(conn, sandbox_id, ghost, target, version, "withdrawn" if cancel else "revised")
    common = {
        "decision_id": target,
        "version": version,
        "ghost_id": ghost["ghost_id"],
        "source_message_id": str(ghost["message_id"]),
    }
    if cancel:
        return target, version, "decision.withdrawn", common
    return (
        target,
        version,
        "decision.revised",
        {
            **common,
            "previous_version": version - 1,
            "text": ghost["proposed_text"],
            "confidence": float(ghost["confidence"]),
        },
    )


def _moved_status(
    conn: psycopg.Connection, sandbox_id: UUID, ghost: dict[str, Any]
) -> Literal["lost_to_competing", "target_moved"]:
    """Why the bump failed: a competitor proposed against the same base version was approved
    (it raced us past the loser sweep, scenario S04), or the target moved for another reason."""
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM ghosts WHERE sandbox_id = %s AND target_decision_id = %s"
        " AND base_version = %s AND status = 'approved' AND ghost_id <> %s)",
        (sandbox_id, ghost["target_decision_id"], ghost["base_version"], ghost["ghost_id"]),
    ).fetchone()
    return "lost_to_competing" if row and row[0] else "target_moved"


def _create_decision(
    conn: psycopg.Connection, sandbox_id: UUID, ghost: dict[str, Any]
) -> tuple[str, int, str, dict[str, Any]]:
    """Section 3b: next ``D-nnn``, the lineage row and its version 1."""
    row = conn.execute(
        "UPDATE sandboxes SET decision_seq = decision_seq + 1 WHERE sandbox_id = %s"
        " RETURNING decision_seq",
        (sandbox_id,),
    ).fetchone()
    assert row is not None, "the ghost's sandbox row is gone"
    decision_id = f"D-{int(row[0]):03d}"
    with conn.cursor(row_factory=dict_row) as cur:
        created = cur.execute(
            "INSERT INTO decisions (sandbox_id, decision_id, title, team, owner_id)"
            " SELECT %(sbx)s, %(id)s, %(title)s,"
            "  coalesce(%(team)s::team_t, p.team, %(default)s::team_t), p.person_id"
            " FROM (SELECT NULL) AS one"
            " LEFT JOIN people p ON p.sandbox_id = %(sbx)s AND p.person_id = %(author)s"
            " RETURNING title, team::text, owner_id",
            {
                "sbx": sandbox_id,
                "id": decision_id,
                "title": ghost["proposed_title"],
                "team": ghost["proposed_team"],
                "default": DEFAULT_TEAM,
                "author": ghost["author_id"],
            },
        ).fetchone()
    assert created is not None
    _insert_version(conn, sandbox_id, ghost, decision_id, 1, "created")
    payload = {
        "decision_id": decision_id,
        "title": created["title"],
        "team": created["team"],
        "version": 1,
        "owner": created["owner_id"],
        "source_message_id": str(ghost["message_id"]),
        "ghost_id": ghost["ghost_id"],
        "text": ghost["proposed_text"],
    }
    return decision_id, 1, "decision.created", payload


def _resolve_losers(conn: psycopg.Connection, sandbox_id: UUID, ghost: dict[str, Any]) -> list[str]:
    """Section 3 step 4: every other pending ghost on the target becomes ``lost_to_competing``.

    ``SKIP LOCKED`` leaves a competitor that another transaction holds (see the module docstring).
    """
    target = ghost["target_decision_id"]
    if target is None:
        return []
    rows = conn.execute(
        "WITH losers AS (SELECT ghost_id, created_at FROM ghosts"
        "  WHERE sandbox_id = %(sbx)s AND target_decision_id = %(target)s AND status = 'pending'"
        "  AND ghost_id <> %(gid)s FOR NO KEY UPDATE SKIP LOCKED)"
        " UPDATE ghosts g SET status = 'lost_to_competing', resolved_at = now(),"
        " resolved_by = 'system' FROM losers"
        " WHERE g.ghost_id = losers.ghost_id RETURNING g.ghost_id, losers.created_at",
        {"sbx": sandbox_id, "target": target, "gid": ghost["ghost_id"]},
    ).fetchall()
    return [r[0] for r in sorted(rows, key=lambda r: (r[1], r[0]))]


# -------------------------------------------------------------------------------------- reject


def reject_review(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    ghost_id: str,
    *,
    transaction_id: UUID,
    actor_id: str,
    origin: str = "external",
    redis_client: redis.Redis | None = None,
    enqueue_prompt_sync: PromptSyncEnqueuer | None = None,
) -> ReviewOutcome:
    """Reject through DV-042's :func:`dv_api.ghost_lifecycle.reject_ghost` (section 4), with the
    same outcome, idempotency and after-commit steps as :func:`approve_ghost`.

    ``result`` is ``rejected`` (200) or a 409 result. A repeated ``transaction_id`` returns the
    first result of that transaction, whether it was an approve or a reject.
    """
    require_idle(conn)
    with conn.transaction():
        previous = stored_result(conn, sandbox_id, transaction_id)
    if previous is not None:
        return previous
    done = ghost_lifecycle.reject_ghost(
        conn,
        sandbox_id,
        ghost_id,
        transaction_id=transaction_id,
        origin=origin,  # type: ignore[arg-type]
        actor_id=actor_id,
    )
    with conn.transaction():
        outcome = ended_early(conn, sandbox_id, transaction_id, done)
    after_commit(
        conn,
        outcome,
        redis_client=redis_client,
        enqueue_retain=None,
        enqueue_prompt_sync=enqueue_prompt_sync,
    )
    return outcome
