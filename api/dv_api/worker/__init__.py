"""The message worker (DV-033): Celery app, ``dv.process_message`` and the stale sweep.

``celery -A dv_api.worker worker --beat`` finds :data:`celery_app` here. The task bodies live in
:mod:`dv_api.worker.process` and :mod:`dv_api.worker.sweep` and run without Celery in tests.
"""

from .app import celery_app

__all__ = ["celery_app"]
