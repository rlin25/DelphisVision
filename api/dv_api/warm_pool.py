"""Keeps ``hindsight.clone.warm_pool_size`` sandboxes ready for new visitors (DV-021).

One process, separate from the API: ``python -m dv_api.warm_pool``. It adds one sandbox at a time
and also reaps sandboxes stranded by a crash, so it is useful with the pool turned off (size 0).
Running a second copy is harmless: both go through the admission lock in ``dv_api.sandboxes``.
"""

import logging
import signal
import sys
import threading

import psycopg

from dv_api.config import Config, ConfigError, load_config
from dv_api.db import connect
from dv_api.memory import MemoryLayer, memory_from_config
from dv_api.sandboxes import ProvisioningFailed, reap_stranded, refill_one

log = logging.getLogger(__name__)

# How soon a claimed sandbox is noticed. Looking costs one small query.
POLL_SECONDS = 5.0


def step(memory: MemoryLayer, config: Config) -> float:
    """Reap, add at most one sandbox, and return how many seconds to wait before the next step."""
    try:
        with connect(autocommit=True) as conn:
            reap_stranded(conn, memory)
            return 0.0 if refill_one(conn, memory, config) else POLL_SECONDS
    except (psycopg.Error, ProvisioningFailed):
        # Every clone costs model calls, so do not retry at the polling pace.
        log.exception("warm pool: retrying in %ss", config.sandbox.sweep_seconds)
        return config.sandbox.sweep_seconds


def run(memory: MemoryLayer, config: Config, stop: threading.Event) -> None:
    while not stop.wait(step(memory, config)):
        pass


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config()
    except ConfigError as exc:
        sys.exit(f"Startup aborted. {exc}")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    run(memory_from_config(config.hindsight), config, stop)


if __name__ == "__main__":
    main()
