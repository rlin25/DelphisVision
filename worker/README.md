# worker

Celery workers (recall, classifier, review routing) land here. The outbox publisher and sweeper (DV-023) live in `api/dv_api/outbox.py` so the API can publish right after commit; the sweeper runs as the `outbox` Compose service (`python -m dv_api.outbox`).
