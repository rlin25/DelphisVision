"""The Celery application (DV-033): Redis broker from ``REDIS_URL``.

Kept free of task code so the API can import it to send tasks by name
(:func:`dv_api.enqueue.enqueue_process_message`) without loading the worker. The worker process
loads the tasks through ``include``.

Run a worker (with the embedded beat that schedules the stale-message sweep)::

    celery -A dv_api.worker worker --beat --loglevel=INFO

Compose runs exactly that as the ``worker`` service. ``--beat`` assumes one worker container;
with several, run beat once on its own (``celery -A dv_api.worker beat``).
"""

import os

from celery import Celery

# The pipeline is bounded by the config's own timeouts: recall (classifier.candidates
# .recall_timeout_seconds, 2 s) and the model call (llm.timeout_seconds, 8 s, retried
# llm.retries = 1 times by the SDK), plus one retry of the whole pipeline. These limits are a
# backstop above that bound; DV-074 owns the full timeout and retry design.
TASK_SOFT_TIME_LIMIT_SECONDS = 60
TASK_TIME_LIMIT_SECONDS = 75

# The stale sweep: queued rows older than the grace are re-enqueued every interval.
SWEEP_TASK_NAME = "dv.sweep_stale_messages"
SWEEP_INTERVAL_SECONDS = 30.0
QUEUED_GRACE_SECONDS = 60.0

# Slack review prompts (DV-045): dv_api.slack_prompts.SWEEP_TASK_NAME / SYNC_INTERVAL_SECONDS.
SLACK_PROMPT_SWEEP_TASK_NAME = "dv.slack_sync_prompts"
SLACK_PROMPT_SWEEP_SECONDS = 5.0

QUEUE = "dv"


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
        },
    )
    return app


celery_app = make_app()
