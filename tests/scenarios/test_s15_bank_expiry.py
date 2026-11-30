"""S15 Bank expiry (seed/golden-cases.json ``scenario_cases``). Implemented by DV-073.

Steps:
    1. Leave a visitor sandbox idle past idle_ttl_seconds
    2. Run the sandbox sweep

Expect:
    - Sandbox state deleted, Hindsight bank deleted, Redis stream removed
    - The same cookie then gets a fresh sandbox
"""

import psycopg
import redis
from test_sandbox_sweep import (  # noqa: F401  (fixtures)
    EVENTS,
    SESSION,
    FlakyDeleteMemory,
    Visit,
    _counts,
    _idle,
    _one,
    _sandbox_of,
    _use,
    config,
    db,
    memory,
    r,
    visit,
)

from dv_api import outbox, sandbox_sweep
from dv_api.config import Config


# The fixtures are imported from test_sandbox_sweep, so the parameters redefine them by design.
def test_s15_bank_expiry(
    visit: Visit,  # noqa: F811
    db: psycopg.Connection,  # noqa: F811
    r: redis.Redis,  # noqa: F811
    memory: FlakyDeleteMemory,  # noqa: F811
    config: Config,  # noqa: F811
) -> None:
    browser = visit()
    cookie = browser.post(SESSION).cookies["dv_session"]
    sbx, bank, _ = _sandbox_of(db, cookie)
    _use(db, r, sbx)
    assert r.exists(outbox.stream_key(sbx)) and bank in memory.banks
    seed_rows = _counts(db, _one(db, "SELECT sandbox_id FROM sandboxes WHERE kind = 'seed'")[0])

    _idle(db, sbx, config)
    assert sandbox_sweep.sweep(db, memory, r) == sandbox_sweep.SweepResult(1, 1, 0)

    assert _sandbox_of(db, cookie)[2] == "deleted"
    assert bank not in memory.banks
    assert not r.exists(outbox.stream_key(sbx))
    assert set(_counts(db, sbx).values()) == {0}
    seed = _one(db, "SELECT sandbox_id FROM sandboxes WHERE kind = 'seed'")[0]
    assert _counts(db, seed) == seed_rows and "dv-seed" in memory.banks

    # A request on the expired session is told to start over, and starting over works.
    assert browser.get(EVENTS, headers={"Cookie": f"dv_session={cookie}"}).status_code == 404
    response = browser.post(SESSION, headers={"Cookie": f"dv_session={cookie}"})
    assert response.status_code == 200
    fresh, fresh_bank, state = _sandbox_of(db, response.cookies["dv_session"])
    assert fresh != sbx and state == "ready" and fresh_bank in memory.banks
    assert _one(db, "SELECT count(*) FROM decisions WHERE sandbox_id = %s", fresh)[0] > 0
