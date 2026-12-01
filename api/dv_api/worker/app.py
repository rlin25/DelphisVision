"""The Celery application (DV-033): Redis broker from ``REDIS_URL``.

Kept free of task code so the API can import it to send tasks by name
(:func:`dv_api.enqueue.enqueue_process_message`) without loading the worker. The worker process
loads the tasks through ``include``.

Run a worker (with the embedded beat that schedules the stale-message and ghost expiry sweeps
the synthetic check and the evidence recovery sweep)::

    celery -A dv_api.worker worker --beat --loglevel=INFO

Compose runs exactly that as the ``worker`` service. ``--beat`` assumes one worker container;
with several, run beat once on its own (``celery -A dv_api.worker beat``).
"""

import math
import os
from dataclasses import dataclass

from celery import Celery

from dv_api.config import Config

# Room above the external calls' own bound for Postgres, the outbox and the ghost (DV-074).
TIME_LIMIT_SLACK_SECONDS = 10
# Between the soft limit (the task gives up and dead-letters the message) and the hard kill.
HARD_LIMIT_GRACE_SECONDS = 15

# Used until the worker has loaded the config (``celeryd_init`` in :mod:`.tasks` replaces them)
# and by processes that only send tasks. Equal to :func:`task_time_limits` of contracts/config.yaml.
TASK_SOFT_TIME_LIMIT_SECONDS = 46
TASK_TIME_LIMIT_SECONDS = 61

# The stale sweep: queued rows older than the grace are re-enqueued every interval.
SWEEP_TASK_NAME = "dv.sweep_stale_messages"
SWEEP_INTERVAL_SECONDS = 30.0
QUEUED_GRACE_SECONDS = 60.0

# Slack review prompts (DV-045): dv_api.slack_prompts.SWEEP_TASK_NAME / SYNC_INTERVAL_SECONDS.
SLACK_PROMPT_SWEEP_TASK_NAME = "dv.slack_sync_prompts"
SLACK_PROMPT_SWEEP_SECONDS = 5.0

# The ghost expiry sweep (DV-042, ghost-state-machine.md section 5): every
# review.expire_sweep_seconds of contracts/config.yaml (a test keeps the two equal).
EXPIRE_TASK_NAME = "dv.expire_ghosts"
EXPIRE_INTERVAL_SECONDS = 15.0

# The synthetic end-to-end check (DV-076, dv_api.synthetic): every
# monitoring.synthetic_interval_seconds of contracts/config.yaml (a test keeps the two equal).
SYNTHETIC_TASK_NAME = "dv.synthetic_check"
SYNTHETIC_INTERVAL_SECONDS = 600.0

# The evidence recovery sweep (DV-066, dv_api.evidence.RESUME_TASK_NAME): re-queues lost retains
# and ends watches that outlived hindsight.consolidation.give_up_seconds. Also run at worker start.
EVIDENCE_RESUME_TASK_NAME = "dv.resume_evidence"
EVIDENCE_RESUME_SECONDS = 30.0

QUEUE = "dv"


@dataclass(frozen=True)
class TimeLimits:
    soft: int  # SoftTimeLimitExceeded: no retry, the message is dead-lettered
    hard: int  # the worker child is killed; the stale sweep dead-letters the message later


def task_time_limits(config: Config) -> TimeLimits:
    """``dv.process_message``'s Celery limits, derived from the config's external-call timeouts.

    One attempt waits on recall for at most ``classifier.candidates.recall_timeout_seconds`` (a
    hard deadline; Hindsight's own ``hindsight.timeout_seconds`` and retry run behind it) and on
    the classifier for ``llm.timeout_seconds`` per try, ``1 + llm.retries`` tries. A failed
    attempt is retried once (``1 + llm.retries`` attempts in all). The soft limit is that bound
    plus :data:`TIME_LIMIT_SLACK_SECONDS`; the hard limit follows after
    :data:`HARD_LIMIT_GRACE_SECONDS`.
    """
    tries = 1 + config.llm.retries
    recall = config.classifier.candidates.recall_timeout_seconds
    if config.classifier.candidates.mode != "recall":
        recall = 0.0
    attempt = recall + config.llm.timeout_seconds * tries
    soft = math.ceil(attempt * tries + TIME_LIMIT_SLACK_SECONDS)
    return TimeLimits(soft=soft, hard=soft + HARD_LIMIT_GRACE_SECONDS)


def processing_abandoned_after_seconds(limits: TimeLimits) -> float:
    """When the stale sweep may fail a ``processing`` message: no worker can still hold it."""
    return QUEUED_GRACE_SECONDS + 2 * limits.hard


def apply_time_limits(app: Celery, limits: TimeLimits) -> None:
    app.conf.task_soft_time_limit = limits.soft
    app.conf.task_time_limit = limits.hard


def make_app(broker_url: str | None = None) -> Celery:
    app = Celery("dv", include=["dv_api.worker.tasks"])
    app.conf.update(
        broker_url=broker_url or os.environ.get("REDIS_URL") or "redis://localhost:6379/0",
        broker_connection_retry_on_startup=True,
        broker_transport_options={"socket_timeout": 2, "socket_connect_timeout": 2},
        # An API request must not hang on a dead broker: two quick retries, then the enqueue
        # raises, the message stays queued and the stale sweep picks it up.
        task_publish_retry_policy={
            "max_retries": 2,
            "interval_start": 0,
            "interval_step": 0.5,
            "interval_max": 1,
        },
        task_default_queue=QUEUE,
        task_ignore_result=True,
        # Redelivery after a crash is harmless: the claim lets only one delivery work.
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_soft_time_limit=TASK_SOFT_TIME_LIMIT_SECONDS,
        task_time_limit=TASK_TIME_LIMIT_SECONDS,
        timezone="UTC",
        beat_schedule={
            "sweep-stale-messages": {"task": SWEEP_TASK_NAME, "schedule": SWEEP_INTERVAL_SECONDS},
            "sync-slack-prompts": {
                "task": SLACK_PROMPT_SWEEP_TASK_NAME,
                "schedule": SLACK_PROMPT_SWEEP_SECONDS,
            },
            "expire-ghosts": {"task": EXPIRE_TASK_NAME, "schedule": EXPIRE_INTERVAL_SECONDS},
            "synthetic-check": {
                "task": SYNTHETIC_TASK_NAME,
                "schedule": SYNTHETIC_INTERVAL_SECONDS,
            },
            "resume-evidence": {
                "task": EVIDENCE_RESUME_TASK_NAME,
                "schedule": EVIDENCE_RESUME_SECONDS,
            },
        },
    )
    return app


celery_app = make_app()
