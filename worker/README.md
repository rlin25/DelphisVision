# worker

The Celery worker code lives in the API package, `api/dv_api/worker/`, so the API and the worker
share one image, one config loader and one set of contracts. This directory holds no code.

- `dv_api/worker/app.py`: the Celery app (`celery_app`), Redis broker from `REDIS_URL`, time limits.
- `dv_api/worker/process.py`: `process_message`, steps a to i of `contracts/ghost-state-machine.md` §1,
  and the `propose_ghost` hook that DV-040 fills in.
- `dv_api/worker/sweep.py`: re-enqueues stale `queued` messages and fails abandoned `processing` ones.
- `dv_api/worker/tasks.py`: the task bindings `dv.process_message(message_id: str)` and
  `dv.sweep_stale_messages()`.

Run it: `celery -A dv_api.worker worker --beat --loglevel=INFO` (the `worker` Compose service).
The dead letter queue is the `dead_letters` table.

The outbox publisher and sweeper (DV-023) live in `api/dv_api/outbox.py` so the API can publish right
after commit; the sweeper runs as the `outbox` Compose service (`python -m dv_api.outbox`).
