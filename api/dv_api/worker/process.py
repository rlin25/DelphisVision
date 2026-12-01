"""``process_message``: one queued message through steps a to i (DV-033).

Contract: ``contracts/ghost-state-machine.md`` section 1. This module is the task body without
Celery: :mod:`dv_api.worker.tasks` wraps :func:`process_message` as ``dv.process_message``, and
tests call it directly with a fake memory layer and recorded model replies.

Transactions, in order:

a. the claim (``queued`` to ``processing``) commits on its own, so a second delivery of the same
   message, or a re-enqueue by the stale sweep, finds nothing to claim and stops;
b. candidate retrieval commits its own steps (``dv_api.candidates``);
c. to i. the classifier's ledger row, the message's outcome, the ghost (through
   :func:`propose_ghost`), the meter and the outbox rows commit together, then the sandbox's
   events are published.

Any exception other than a model call failure gets one retry of steps b to i (``llm.retries``).
A model call failure is final, because ``AnthropicModelClient`` already retried it ``llm.retries``
times. When the attempts run out, the message is ``failed``, a ``dead_letters`` row is written
(the dead letter queue of DECISIONS.md) and ``message.failed`` is emitted; the failed call is not
counted unless ``budget.count_failed_attempts``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol
from uuid import UUID

import psycopg
import redis
from psycopg.types.json import Jsonb

from dv_api import ghosts
from dv_api.candidates import CandidateSet, record_component_state, retrieve_candidates
from dv_api.classifier import ClassifierResult, ModelCallError, ModelClient, classify_and_record
from dv_api.config import Config
from dv_api.enqueue import PROCESS_MESSAGE_TASK
from dv_api.memory import MemoryLayer, MemoryLayerError
from dv_api.outbox import publish_sandbox, write_event
from dv_api.usage import release_message_usage

log = logging.getLogger(__name__)

PROCESS_TASK_NAME = PROCESS_MESSAGE_TASK  # "dv.process_message"
ADVERSARY_TASK_NAME = "dv.adversary_challenge"  # registered in .tasks; the job is dv_api.adversary

Status = Literal["processed", "dropped", "failed", "skipped"]
# Why a message ended ``dropped``; stored in ``messages.error`` so the chat can pick its reply.
DropReason = Literal["not_decision", "below_floor", "target_not_candidate", "pending_cap"]
FailReason = Literal["timeout", "memory_layer_down", "model_error"]  # FailedPayload.reason

# contracts/config.yaml review.ghost_ttl_seconds; the worker passes the loaded value.
DEFAULT_GHOST_TTL_SECONDS = 600

# The chat replies of section 1 steps d and f, for the sim chat and the Slack adapter.
REPLY_NOT_A_DECISION = "Nothing here looked like a decision."
REPLY_PENDING_CAP = "There are already several changes waiting. Review those first, then try again."


@dataclass(frozen=True)
class ClaimedMessage:
    """The message row as the worker claimed it."""

    message_id: UUID
    sandbox_id: UUID
    text: str
    transaction_id: UUID
    origin: str
    source: str
    author_id: str


class GhostHook(Protocol):
    def __call__(
        self,
        conn: psycopg.Connection,
        message: ClaimedMessage,
        result: ClassifierResult,
        candidates: CandidateSet,
    ) -> str | None: ...


def propose_ghost(
    conn: psycopg.Connection,
    message: ClaimedMessage,
    result: ClassifierResult,
    candidates: CandidateSet,
    *,
    ttl_seconds: int = DEFAULT_GHOST_TTL_SECONDS,
) -> str | None:
    """Step g: create the ghost and write ``ghost.proposed`` (and ``ghost.competing``).

    Runs inside the step c to i transaction, after the label, floor, target and pending-cap
    checks passed, so ``result.label`` is ``new_decision``, ``revision`` or ``cancellation`` and a
    revision's or cancellation's target is one of ``candidates`` and still active. Returns the
    new ghost ID, or None if no ghost was created (the target stopped being active meanwhile).

    The worker binds ``ttl_seconds`` to ``review.ghost_ttl_seconds``. The ghost also stores how
    its candidates were found (``candidate_source``, ``candidate_matches``) for DV-078.
    """
    return ghosts.create_ghost(
        conn,
        message.sandbox_id,
        message.message_id,
        proposal_from(result, message, candidates),
        ttl_seconds=ttl_seconds,
        transaction_id=message.transaction_id,
        origin="system" if message.origin == "system" else "external",
        candidates=candidates,
    )


def proposal_from(
    result: ClassifierResult, message: ClaimedMessage, candidates: CandidateSet
) -> ghosts.Proposal:
    """The ghost's fields from the classifier answer (section 2 "On creation").

    ``proposed_text`` is the classifier ``statement``. A cancellation may come without one; it
    then reads ``Withdrawn: <target title>.``. A new decision without a statement (the schema
    forbids it, so this is only a guard) falls back to the message text.
    """
    kind = result.label
    assert kind != "not_decision", "propose_ghost is never called for not_decision"
    text = (result.statement or "").strip()
    if not text and kind == "cancellation":
        titles = {c.decision_id: c.title for c in candidates.candidates}
        text = (
            f"Withdrawn: {titles.get(result.target_decision_id or '', result.target_decision_id)}."
        )
    if not text:
        text = message.text.strip() or kind
    text = text[: ghosts.MAX_PROPOSED_TEXT]
    if kind == "new_decision":
        title = (result.title or "").strip() or text
        return ghosts.Proposal(
            kind,
            text,
            result.confidence,
            proposed_title=title[: ghosts.MAX_PROPOSED_TITLE],
            proposed_team=result.team,
        )
    return ghosts.Proposal(
        kind, text, result.confidence, target_decision_id=result.target_decision_id
    )


@dataclass
class WorkerDeps:
    config: Config
    memory: MemoryLayer
    client: ModelClient
    redis: redis.Redis | None = None  # None: the outbox sweeper publishes instead
    # None: :func:`propose_ghost` with ``review.ghost_ttl_seconds``. Tests replace it.
    propose_ghost: GhostHook | None = None
    # Called after commit with each new ghost ID when ``adversary.enabled`` (step h).
    enqueue_adversary: Callable[[str], None] | None = None
    # Called after commit with each new ghost ID of a Slack message: posts its review prompt
    # (``dv.slack_sync_prompt``, DV-045). The prompt sweep covers a failed enqueue.
    enqueue_slack_prompt: Callable[[str], None] | None = None


@dataclass(frozen=True)
class ProcessOutcome:
    message_id: UUID
    status: Status
    label: str | None = None
    confidence: float | None = None
    target_decision_id: str | None = None
    reason: DropReason | FailReason | None = None
    candidate_source: str | None = None
    candidate_ids: tuple[str, ...] = field(default_factory=tuple)
    ghost_id: str | None = None
    attempts: int = 0


class _Failed(Exception):
    def __init__(self, reason: FailReason, error: str, attempts: int) -> None:
        super().__init__(error)
        self.reason: FailReason = reason
        self.error = error
        self.attempts = attempts


def process_message(conn: psycopg.Connection, message_id: UUID, deps: WorkerDeps) -> ProcessOutcome:
    """Run steps a to i for one message. ``conn`` must not be inside a transaction."""
    message = claim(conn, message_id)
    if message is None:
        log.info("process_message: %s is not queued; nothing to do", message_id)
        return ProcessOutcome(message_id, "skipped")
    try:
        outcome = _with_retry(conn, message, deps)
    except _Failed as failure:
        _record_failure(conn, message, failure, deps)
        _publish(conn, message.sandbox_id, deps)
        return ProcessOutcome(
            message_id, "failed", reason=failure.reason, attempts=failure.attempts
        )
    _publish(conn, message.sandbox_id, deps)
    if outcome.ghost_id is not None and deps.enqueue_adversary and deps.config.adversary.enabled:
        try:
            deps.enqueue_adversary(outcome.ghost_id)  # step h, after commit
        except Exception:
            log.exception("process_message: adversary enqueue failed for %s", outcome.ghost_id)
    if outcome.ghost_id is not None and deps.enqueue_slack_prompt and message.source == "slack":
        try:
            deps.enqueue_slack_prompt(outcome.ghost_id)
        except Exception:
            log.exception("process_message: Slack prompt enqueue failed for %s", outcome.ghost_id)
    return outcome


def claim(conn: psycopg.Connection, message_id: UUID) -> ClaimedMessage | None:
    """Step a. Only a ``queued`` row is claimed, so each message is processed once."""
    with conn.transaction():
        row = conn.execute(
            "UPDATE messages SET status = 'processing'"
            " WHERE message_id = %s AND status = 'queued'"
            " RETURNING message_id, sandbox_id, text, transaction_id, origin::text,"
            " source::text, author_id",
            (message_id,),
        ).fetchone()
    return None if row is None else ClaimedMessage(*row)


def _with_retry(
    conn: psycopg.Connection, message: ClaimedMessage, deps: WorkerDeps
) -> ProcessOutcome:
    attempts = 1 + deps.config.llm.retries
    for attempt in range(1, attempts + 1):
        try:
            return _attempt(conn, message, deps, attempt)
        except ModelCallError as exc:
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                conn.rollback()
            reason: FailReason = "timeout" if exc.kind == "timeout" else "model_error"
            raise _Failed(reason, f"ModelCallError: {exc}", attempt) from exc
        except Exception as exc:
            final = attempt == attempts or _is_time_limit(exc)
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                conn.rollback()
            # Never str(exc) for unknown errors: a database error can echo the visitor's text.
            detail = str(exc) if isinstance(exc, MemoryLayerError) else ""
            error = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
            log.warning(
                "process_message: attempt %d of %d for %s failed: %s",
                attempt,
                attempts,
                message.message_id,
                error,
                exc_info=True,
            )
            if final:
                raise _Failed(_fail_reason(exc), error, attempt) from exc
    raise AssertionError("unreachable")


def _is_time_limit(exc: Exception) -> bool:
    # Celery's soft time limit (dv_api.worker.app): no retry, the hard limit is near.
    return type(exc).__name__ == "SoftTimeLimitExceeded"


def _fail_reason(exc: Exception) -> FailReason:
    if isinstance(exc, MemoryLayerError):
        return "timeout" if exc.kind == "timeout" else "memory_layer_down"
    if isinstance(exc, TimeoutError) or _is_time_limit(exc):
        return "timeout"
    return "model_error"


def _attempt(
    conn: psycopg.Connection, message: ClaimedMessage, deps: WorkerDeps, attempt: int
) -> ProcessOutcome:
    config = deps.config
    # b. candidates (commits its own steps; falls back to all active, never raises for recall)
    candidates = retrieve_candidates(
        conn,
        deps.memory,
        message.sandbox_id,
        message.text,
        transaction_id=message.transaction_id,
        settings=config.classifier.candidates,
    )
    candidate_ids = tuple(c.decision_id for c in candidates.candidates)

    # c. one classifier call; its ledger row joins this transaction
    try:
        result = classify_and_record(
            conn,
            message.text,
            candidates.candidates,
            client=deps.client,
            config=config,
            sandbox_id=message.sandbox_id,
            message_id=message.message_id,
            transaction_id=message.transaction_id,
        )
    except ModelCallError as exc:
        # The health badge (DV-075): told once per change, like the memory layer's state.
        record_component_state(
            conn,
            message.sandbox_id,
            "model_provider",
            "slow" if exc.kind == "timeout" else "down",
            message.transaction_id,
        )
        conn.commit()  # keep the zero-token ledger row of the failed call
        raise
    record_component_state(conn, message.sandbox_id, "model_provider", "ok", message.transaction_id)

    def make(
        status: Status, reason: DropReason | None, ghost_id: str | None = None
    ) -> ProcessOutcome:
        return ProcessOutcome(
            message.message_id,
            status,
            label=result.label,
            confidence=result.confidence,
            target_decision_id=result.target_decision_id,
            reason=reason,
            candidate_source=candidates.source,
            candidate_ids=candidate_ids,
            ghost_id=ghost_id,
            attempts=attempt,
        )

    # d. to i. in the transaction classify_and_record opened; committed together
    outcome = _decide(conn, message, result, candidates, deps, make)
    conn.commit()
    return outcome


def _decide(
    conn: psycopg.Connection,
    message: ClaimedMessage,
    result: ClassifierResult,
    candidates: CandidateSet,
    deps: WorkerDeps,
    make: Callable[..., ProcessOutcome],
) -> ProcessOutcome:
    config = deps.config
    candidate_ids = tuple(c.decision_id for c in candidates.candidates)
    # d. not a decision, or below the floor
    drop: DropReason | None = None
    if result.label == "not_decision":
        drop = "not_decision"
    elif result.confidence < config.classifier.floor:
        drop = "below_floor"
    # e. a revision or cancellation must name an offered candidate that is still active
    elif result.label in ("revision", "cancellation") and not _target_ok(
        conn, message.sandbox_id, result.target_decision_id, candidate_ids
    ):
        drop = "target_not_candidate"
    if drop is not None:
        _finish(conn, message, result, "dropped", drop)
        _charge(conn, message)
        return make("dropped", drop)

    # f. too many pending ghosts: refused and not counted in the meter. The sandbox lock makes
    # the count and the insert of step g one step for concurrent workers of this sandbox.
    ghosts.lock_sandbox(conn, message.sandbox_id)
    if (
        ghosts.count_pending(conn, message.sandbox_id)
        >= config.review.max_pending_ghosts_per_sandbox
    ):
        release_message_usage(conn, config, message_id=message.message_id)
        _finish(conn, message, result, "dropped", "pending_cap")
        return make("dropped", "pending_cap")

    # g. the ghost (DV-040) and its events
    if deps.propose_ghost is not None:
        ghost_id = deps.propose_ghost(conn, message, result, candidates)
    else:
        ghost_id = propose_ghost(
            conn, message, result, candidates, ttl_seconds=config.review.ghost_ttl_seconds
        )

    # i. processed, meter charged, usage.updated
    _finish(conn, message, result, "processed", None)
    _charge(conn, message)
    return make("processed", None, ghost_id)


def _target_ok(
    conn: psycopg.Connection, sandbox_id: UUID, target: str | None, candidate_ids: tuple[str, ...]
) -> bool:
    if target is None or target not in candidate_ids:
        return False
    row = conn.execute(
        "SELECT status::text FROM decisions WHERE sandbox_id = %s AND decision_id = %s",
        (sandbox_id, target),
    ).fetchone()
    return row is not None and row[0] == "active"


def _finish(
    conn: psycopg.Connection,
    message: ClaimedMessage,
    result: ClassifierResult,
    status: Literal["processed", "dropped"],
    reason: DropReason | None,
) -> None:
    conn.execute(
        "UPDATE messages SET status = %s, label = %s, target_decision_id = %s, confidence = %s,"
        " error = %s, processed_at = now() WHERE message_id = %s",
        (
            status,
            result.label,
            result.target_decision_id,
            result.confidence,
            reason,
            message.message_id,
        ),
    )


def _charge(conn: psycopg.Connection, message: ClaimedMessage) -> None:
    """Mark the message counted in the meter.

    The classifier's ledger row, the session's mirror columns and ``usage.updated`` were written
    by ``classify_and_record`` (``dv_api.usage.record_usage``) in this transaction.
    """
    conn.execute(
        "UPDATE messages SET counted_in_meter = true WHERE message_id = %s", (message.message_id,)
    )


def _record_failure(
    conn: psycopg.Connection, message: ClaimedMessage, failure: _Failed, deps: WorkerDeps
) -> None:
    log.error(
        "process_message: %s failed after %d attempt(s): %s",
        message.message_id,
        failure.attempts,
        failure.error,
    )
    with conn.transaction():
        record_dead_letter(
            conn,
            message.sandbox_id,
            message.message_id,
            reason=failure.reason,
            error=failure.error,
            attempts=failure.attempts,
            transaction_id=message.transaction_id,
        )


def record_dead_letter(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    message_id: UUID,
    *,
    reason: FailReason,
    error: str,
    attempts: int,
    transaction_id: UUID,
) -> None:
    """Mark the message ``failed``, add its ``dead_letters`` row and write ``message.failed``.

    Runs in the caller's transaction.
    """
    conn.execute(
        "UPDATE messages SET status = 'failed', error = %s, processed_at = now()"
        " WHERE message_id = %s",
        (reason, message_id),
    )
    conn.execute(
        "INSERT INTO dead_letters (sandbox_id, message_id, task, error, payload, attempts)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (
            sandbox_id,
            message_id,
            PROCESS_TASK_NAME,
            error,
            Jsonb({"message_id": str(message_id), "reason": reason}),
            attempts,
        ),
    )
    write_event(
        conn,
        sandbox_id,
        "message.failed",
        transaction_id=transaction_id,
        origin="system",
        payload={"message_id": str(message_id), "reason": reason, "retryable": True},
    )


def _publish(conn: psycopg.Connection, sandbox_id: UUID, deps: WorkerDeps) -> None:
    if deps.redis is None:
        return
    try:
        publish_sandbox(conn, deps.redis, sandbox_id, maxlen=deps.config.events.stream_maxlen)
    except (redis.RedisError, psycopg.Error):
        log.exception("process_message: publish failed for %s; the sweeper retries", sandbox_id)
