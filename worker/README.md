# worker

The Celery worker code lives in the API package, `api/dv_api/worker/`, so the API and the worker
share one image, one config loader and one set of contracts. This directory holds no code.

- `dv_api/worker/app.py`: the Celery app (`celery_app`), Redis broker from `REDIS_URL`, time limits.
- `dv_api/worker/process.py`: `process_message`, steps a to i of `contracts/ghost-state-machine.md` §1.
- `dv_api/worker/sweep.py`: re-enqueues stale `queued` messages and fails abandoned `processing` ones.
- `dv_api/worker/tasks.py`: every Celery task binding: `dv.process_message`, `dv.adversary_challenge`,
  `dv.retain_version`, `dv.watch_evidence`, `dv.slack_sync_prompt`, and the beat tasks
  `dv.sweep_stale_messages`, `dv.slack_sync_prompts`, `dv.expire_ghosts`, `dv.synthetic_check`,
  `dv.resume_evidence`. The table with triggers is in `docs/ARCHITECTURE.md`.

Run it: `celery -A dv_api.worker worker --beat --loglevel=INFO` (the `worker` Compose service).
The dead letter queue is the `dead_letters` table.

The outbox publisher and sweeper (DV-023) live in `api/dv_api/outbox.py` so the API can publish right
after commit; the sweeper runs as the `outbox` Compose service (`python -m dv_api.outbox`).
