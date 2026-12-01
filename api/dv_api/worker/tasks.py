"""Celery task bindings. Loaded by the worker process only (``include`` in :mod:`.app`)."""

import logging
from functools import cache
from typing import Any
from uuid import UUID

from celery import signals

from dv_api.adversary import challenge_ghost
from dv_api.classifier import AnthropicModelClient
from dv_api.config import load_config
from dv_api.db import connect
from dv_api.enqueue import enqueue_process_message
from dv_api.evidence import (
    RESUME_TASK_NAME,
    WATCH_TASK_NAME,
    resume_evidence,
    retain_version,
    watch_evidence,
)
from dv_api.ghost_lifecycle import expire_ghosts
from dv_api.memory import memory_from_config
from dv_api.outbox import redis_client
from dv_api.outbox import sweep as publish_outbox
from dv_api.review import RETAIN_TASK_NAME
from dv_api.slack_prompts import SYNC_TASK_NAME, client_from_config, sync_owner_sandbox, sync_prompt
from dv_api.synthetic import alerter_from_env, check_and_record

from .app import (
    EVIDENCE_RESUME_TASK_NAME,
    EXPIRE_TASK_NAME,
    QUEUED_GRACE_SECONDS,
    SLACK_PROMPT_SWEEP_TASK_NAME,
    SWEEP_TASK_NAME,
    SYNTHETIC_TASK_NAME,
    apply_time_limits,
    celery_app,
    processing_abandoned_after_seconds,
    task_time_limits,
)
from .process import ADVERSARY_TASK_NAME, PROCESS_TASK_NAME, WorkerDeps, process_message
from .sweep import requeue_stale

log = logging.getLogger(__name__)


def _enqueue_adversary(ghost_id: str) -> None:
    celery_app.send_task(ADVERSARY_TASK_NAME, args=[ghost_id])


def _enqueue_slack_prompt(ghost_id: str) -> None:
    celery_app.send_task(SYNC_TASK_NAME, args=[ghost_id])


def _schedule(name: str, args: list[Any], countdown: float) -> None:
    celery_app.send_task(name, args=args, countdown=countdown or None)


@cache
def worker_deps() -> WorkerDeps:
    """Built once per worker process from the runtime config. Tests replace this."""
    config = load_config()
    return WorkerDeps(
        config=config,
        memory=memory_from_config(config.hindsight),
        client=AnthropicModelClient(config.llm),
        redis=redis_client(),
        enqueue_adversary=_enqueue_adversary,
        enqueue_slack_prompt=_enqueue_slack_prompt,
    )


@signals.celeryd_init.connect
def configure_worker(**_: Any) -> None:  # noqa: ANN401 - Celery signal kwargs
    """Before the worker starts: time limits from the loaded config (DV-074)."""
    limits = task_time_limits(worker_deps().config)
    apply_time_limits(celery_app, limits)
    process_message_task.soft_time_limit = limits.soft
    process_message_task.time_limit = limits.hard
    log.info("worker: dv.process_message limits soft %ss, hard %ss", limits.soft, limits.hard)


@signals.worker_ready.connect
def resume_evidence_at_start(**_: Any) -> None:  # noqa: ANN401 - Celery signal kwargs
    """Startup task (ghost-state-machine.md section 3): re-queue lost retains right away."""
    try:
        celery_app.send_task(RESUME_TASK_NAME)
    except Exception:
        log.exception("worker: could not queue %s at start; the beat runs it", RESUME_TASK_NAME)


@celery_app.task(name=PROCESS_TASK_NAME)
def process_message_task(message_id: str) -> str:
    """``dv.process_message(message_id)``: steps a to i. Returns the message's final status."""
    with connect() as conn:
        outcome = process_message(conn, UUID(message_id), worker_deps())
    log.info("process_message: %s -> %s", message_id, outcome.status)
    return outcome.status


@celery_app.task(name=ADVERSARY_TASK_NAME)
def adversary_challenge_task(ghost_id: str) -> str:
    """``dv.adversary_challenge(ghost_id)``: one adversary call per ghost (DV-070)."""
    d = worker_deps()
    with connect() as conn:
        outcome = challenge_ghost(
            conn, ghost_id, config=d.config, client=d.client, redis_client=d.redis
        )
    log.info("adversary_challenge: %s -> %s (%s)", ghost_id, outcome.status, outcome.reason)
    return outcome.status


@celery_app.task(name=SWEEP_TASK_NAME)
def sweep_stale_messages() -> int:
    """Re-enqueue stale ``queued`` messages; fail ``processing`` ones the worker abandoned."""
    with connect() as conn:
        result = requeue_stale(
            conn,
            enqueue_process_message,
            queued_after_seconds=QUEUED_GRACE_SECONDS,
            processing_after_seconds=processing_abandoned_after_seconds(
                task_time_limits(worker_deps().config)
            ),
        )
    return len(result.requeued)


@celery_app.task(name=SYNC_TASK_NAME)
def slack_sync_prompt_task(ghost_id: str) -> str:
    """``dv.slack_sync_prompt(ghost_id)``: post or ``chat.update`` one ghost's review prompt."""
    deps = worker_deps()
    slack = client_from_config(deps.config)
    if slack is None or deps.redis is None:
        return "skipped"
    with connect(autocommit=True) as conn:
        return sync_prompt(conn, deps.redis, slack, deps.config, ghost_id)


@celery_app.task(name=SLACK_PROMPT_SWEEP_TASK_NAME)
def slack_sync_prompts_task() -> int:
    """``dv.slack_sync_prompts``: reconcile every open or recently resolved owner-sandbox prompt."""
    deps = worker_deps()
    slack = client_from_config(deps.config)
    if slack is None or deps.redis is None:
        return 0
    with connect(autocommit=True) as conn:
        results = sync_owner_sandbox(conn, deps.redis, slack, deps.config)
    return sum(1 for r in results.values() if r in ("posted", "updated"))


@celery_app.task(name=EXPIRE_TASK_NAME)
def expire_ghosts_task() -> int:
    """``dv.expire_ghosts``: expire overdue pending ghosts, then publish their events.

    The publish is best effort: rows it misses stay unpublished for the outbox sweeper.
    """
    with connect() as conn:
        expired = expire_ghosts(conn)
        if expired:
            try:
                publish_outbox(conn, redis_client())
            except Exception:
                log.exception("expire_ghosts: publish failed; the outbox sweeper retries")
    return expired


@celery_app.task(name=SYNTHETIC_TASK_NAME)
def synthetic_check_task() -> str:
    """``dv.synthetic_check``: one synthetic message in the hidden sandbox (DV-076)."""
    deps = worker_deps()
    r = deps.redis if deps.redis is not None else redis_client()
    with connect(autocommit=True) as conn:
        state = check_and_record(conn, deps, r, alerter_from_env())
    if state is None:
        return "skipped"
    return "pass" if state.ok else "fail"


@celery_app.task(name=RETAIN_TASK_NAME)
def retain_version_task(sandbox_id: str, decision_id: str, version: int) -> str:
    """``dv.retain_version(sandbox_id, decision_id, version)``: queued by approve after commit."""
    d = worker_deps()
    with connect(autocommit=True) as conn:
        status = retain_version(
            conn,
            d.memory,
            d.config,
            UUID(sandbox_id),
            decision_id,
            int(version),
            schedule=_schedule,
            redis_client=d.redis,
        )
    log.info("retain_version: %s %s v%s -> %s", sandbox_id, decision_id, version, status)
    return status


@celery_app.task(name=WATCH_TASK_NAME)
def watch_evidence_task(sandbox_id: str, decision_id: str, version: int, errors: int = 0) -> str:
    """``dv.watch_evidence(sandbox_id, decision_id, version, errors)``: one consolidation check."""
    d = worker_deps()
    with connect(autocommit=True) as conn:
        outcome = watch_evidence(
            conn,
            d.memory,
            d.config,
            UUID(sandbox_id),
            decision_id,
            int(version),
            errors=int(errors),
            schedule=_schedule,
            redis_client=d.redis,
        )
    if outcome.status != "gathering":
        log.info(
            "watch_evidence: %s %s v%s -> %s", sandbox_id, decision_id, version, outcome.status
        )
    return outcome.status


@celery_app.task(name=EVIDENCE_RESUME_TASK_NAME)
def resume_evidence_task() -> int:
    """``dv.resume_evidence``: re-queue lost retains and end watches past their deadline."""
    with connect(autocommit=True) as conn:
        result = resume_evidence(conn, worker_deps().config, schedule=_schedule)
    return len(result.retains) + len(result.watches)
