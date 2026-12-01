"""The synthetic end-to-end check, its alert and the "demo is resting" state (DV-076).

Contract: ``contracts/config.yaml`` ``monitoring``, ``DECISIONS.md`` (Operations: "a synthetic
end-to-end message every 10 minutes in a hidden test sandbox. On failure: alert and the page
switches to 'demo is resting'"), ``ACCEPTANCE.md`` drill C8.

One run (:func:`run_check`, the Celery task ``dv.synthetic_check`` every
``monitoring.synthetic_interval_seconds``):

1. **The hidden sandbox.** One ``kind = 'synthetic'`` sandbox, bank
   ``hindsight.bank_prefix + "synthetic"``. It has no session and no expiry, so no visitor can
   reach it and the idle sweep leaves it alone. Every run wipes what earlier runs left (review
   actions, ghosts, messages, events, graph rows) and copies the seed rows again, so a seed reload
   reaches it and a run that died half way cannot leave a pending ghost behind. The bank is cloned
   from the seed bank once, when the sandbox is created; until a clone succeeds the sandbox stays
   ``provisioning`` and later runs try again (recall falls back to every active decision meanwhile).
2. **The message.** ``monitoring.synthetic_message`` is stored (source ``synthetic``, origin
   ``external``) and run through the real pipeline, :func:`dv_api.worker.process.process_message`,
   with the worker's memory layer and model client but no adversary call and no Slack prompt.
   The run passes when the message is ``processed`` and a ghost was proposed; the ghost is then
   rejected (``resolved_by = 'system'``), so the graph never changes.
3. **The ledger.** The classifier's row is on a synthetic sandbox, so
   :func:`dv_api.usage.record_usage` leaves it uncounted unless ``monitoring.counted_in_budget``.
4. **The outcome** goes to Redis (:data:`STATE_KEY`): when it ran, whether it passed and how many
   runs in a row failed. ``failures_before_alert`` failures in a row send one alert through the
   :class:`Alerter`; the first pass after an alert sends a recovery notice.
   ``failures_before_resting`` failures in a row make the demo rest: ``GET /health`` reports
   ``demo_state = resting``, ``POST /session`` refuses new visitors with 503 ``resting``, and the
   page shows "The demo is resting". One pass ends it.

Alerts always go to the log at ERROR. When ``DV_ALERT_WEBHOOK_URL`` is set they are also posted
there as ``{"text": ...}`` JSON (a Slack incoming webhook, or anything that takes that shape).
The URL is a secret: it comes from the environment and is never logged.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

import psycopg
import redis
import redis.asyncio as aioredis
from psycopg.pq import TransactionStatus

from dv_api import outbox
from dv_api.config import Config, MonitoringConfig
from dv_api.ghost_lifecycle import SYSTEM_ACTOR, reject_ghost
from dv_api.memory import MemoryLayer
from dv_api.sandboxes import copy_seed_rows
from dv_api.worker.process import WorkerDeps, process_message

log = logging.getLogger(__name__)

STATE_KEY = "dv:synthetic:state"
LOCK_KEY = "dv:synthetic:lock"
SANDBOX_NAME = "synthetic"  # bank: hindsight.bank_prefix + this
AUTHOR_ID = "synthetic-check"
ALERT_WEBHOOK_ENV = "DV_ALERT_WEBHOOK_URL"
ALERT_TIMEOUT_SECONDS = 5.0
COPY_TIMEOUT_SECONDS = 60.0

# Children before parents. Decisions cascade to versions, decision_people, edges and evidence.
_WIPED_TABLES = ("review_actions", "ghosts", "messages", "event_log", "decisions", "people")


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SyntheticState:
    checked_at: datetime
    ok: bool
    failures: int  # runs in a row that failed; 0 after a pass
    alerted: bool  # an alert went out for the current failure streak
    detail: str = ""

    def resting(self, monitoring: MonitoringConfig) -> bool:
        return self.failures >= monitoring.failures_before_resting

    def to_redis(self) -> dict[str, str]:
        return {
            "checked_at": self.checked_at.isoformat(),
            "ok": "1" if self.ok else "0",
            "failures": str(self.failures),
            "alerted": "1" if self.alerted else "0",
            "detail": self.detail,
        }

    @classmethod
    def from_redis(cls, raw: dict[bytes, bytes] | dict[str, str]) -> SyntheticState | None:
        fields = {
            (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
            for k, v in raw.items()
        }
        if "checked_at" not in fields:
            return None
        try:
            return cls(
                checked_at=datetime.fromisoformat(fields["checked_at"]),
                ok=fields.get("ok") == "1",
                failures=int(fields.get("failures", "0")),
                alerted=fields.get("alerted") == "1",
                detail=fields.get("detail", ""),
            )
        except ValueError:
            return None


def read_state(r: redis.Redis, key: str = STATE_KEY) -> SyntheticState | None:
    return SyntheticState.from_redis(r.hgetall(key))  # type: ignore[arg-type]


async def read_state_async(r: aioredis.Redis, key: str = STATE_KEY) -> SyntheticState | None:
    return SyntheticState.from_redis(await r.hgetall(key))


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Alert:
    kind: str  # "failing" or "recovered"
    text: str


class Alerter(Protocol):
    def send(self, alert: Alert) -> None: ...


class LogAlerter:
    """Always on: the alert is an ERROR line (a recovery an INFO line) in the worker's log."""

    def send(self, alert: Alert) -> None:
        level = logging.ERROR if alert.kind == "failing" else logging.INFO
        log.log(level, "ALERT synthetic check %s: %s", alert.kind, alert.text)


class WebhookAlerter:
    """Posts ``{"text": ...}`` to a webhook URL (Slack incoming webhooks take this shape)."""

    def __init__(self, url: str, timeout: float = ALERT_TIMEOUT_SECONDS) -> None:
        self._url = url
        self._timeout = timeout

    def send(self, alert: Alert) -> None:
        body = json.dumps({"text": f"Delphi's Vision: {alert.text}"}).encode()
        request = urllib.request.Request(
            self._url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(request, timeout=self._timeout) as response:  # noqa: S310
            if response.status >= 300:
                raise OSError(f"alert webhook answered HTTP {response.status}")


class FanOutAlerter:
    def __init__(self, *alerters: Alerter) -> None:
        self.alerters = alerters

    def send(self, alert: Alert) -> None:
        errors: list[Exception] = []
        for alerter in self.alerters:
            try:
                alerter.send(alert)
            except Exception as exc:  # one dead channel must not silence the others
                errors.append(exc)
                log.warning("synthetic: %s failed: %s", type(alerter).__name__, type(exc).__name__)
        if errors:
            raise errors[0]


def alerter_from_env(env: dict[str, str] | None = None) -> Alerter:
    env = dict(os.environ) if env is None else env
    url = env.get(ALERT_WEBHOOK_ENV, "").strip()
    return FanOutAlerter(LogAlerter(), WebhookAlerter(url)) if url else LogAlerter()


# ---------------------------------------------------------------------------
# Recording an outcome
# ---------------------------------------------------------------------------


def record_outcome(
    r: redis.Redis,
    monitoring: MonitoringConfig,
    alerter: Alerter,
    *,
    ok: bool,
    detail: str = "",
    now: datetime | None = None,
    key: str = STATE_KEY,
) -> SyntheticState:
    """Store one run's outcome, and alert on the streak's ``failures_before_alert``-th failure.

    An alert that could not be sent is tried again on the next failure. Only one check runs at a
    time (:data:`LOCK_KEY`), so read-modify-write is safe here.
    """
    now = now or datetime.now(UTC)
    previous = read_state(r, key)
    failures = 0 if ok else (previous.failures if previous else 0) + 1
    alerted = previous.alerted if previous and not ok else False
    state = SyntheticState(now, ok, failures, alerted, detail[:200])

    if not ok and failures >= monitoring.failures_before_alert and not alerted:
        text = (
            f"the synthetic check failed {failures} times in a row ({detail or 'no detail'})."
            + (" The demo is resting." if state.resting(monitoring) else "")
        )
        if _send(alerter, Alert("failing", text)):
            state = replace(state, alerted=True)
    elif ok and previous is not None and previous.alerted:
        if not _send(alerter, Alert("recovered", "the synthetic check passed; the demo is live.")):
            log.warning("synthetic: the recovery notice was not sent")
    r.hset(key, mapping=state.to_redis())  # type: ignore[arg-type]
    return state


def _send(alerter: Alerter, alert: Alert) -> bool:
    try:
        alerter.send(alert)
    except Exception:
        log.exception("synthetic: alert %s could not be sent", alert.kind)
        return False
    return True


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    detail: str
    sandbox_id: UUID | None = None
    message_id: UUID | None = None
    ghost_id: str | None = None


def bank_id(config: Config) -> str:
    return f"{config.hindsight.bank_prefix}{SANDBOX_NAME}"


def prepare_sandbox(conn: psycopg.Connection, memory: MemoryLayer, config: Config) -> UUID:
    """Create the hidden sandbox if needed, then reset it to the seed. Autocommit connection."""
    if not conn.autocommit or conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("needs an idle autocommit connection; each step commits by itself")
    bank = bank_id(config)
    with conn.transaction():
        row = conn.execute(
            "INSERT INTO sandboxes (kind, state, bank_id) VALUES ('synthetic', 'provisioning', %s)"
            " ON CONFLICT (bank_id) DO UPDATE SET last_active_at = now()"
            " WHERE sandboxes.kind = 'synthetic'"
            " RETURNING sandbox_id, state::text",
            (bank,),
        ).fetchone()
    if row is None:
        raise RuntimeError(f"bank {bank!r} belongs to a sandbox that is not kind 'synthetic'")
    sandbox_id, state = row

    if state != "ready":
        try:
            memory.delete_bank(bank)
            memory.clone_bank(config.seed.seed_bank_id, bank)
            state = "ready"
        except Exception:
            # Recall falls back to every active decision; the next run tries the clone again.
            log.warning("synthetic: bank clone failed; retried next run", exc_info=True)

    with conn.transaction():
        conn.execute("SELECT 1 FROM sandboxes WHERE sandbox_id = %s FOR UPDATE", (sandbox_id,))
        outbox.lock_publisher(conn, sandbox_id)
        for table in _WIPED_TABLES:
            conn.execute(f"DELETE FROM {table} WHERE sandbox_id = %s", (sandbox_id,))
        copy_seed_rows(conn, config.seed.seed_bank_id, sandbox_id, COPY_TIMEOUT_SECONDS)
        conn.execute("UPDATE sandboxes SET state = %s WHERE sandbox_id = %s", (state, sandbox_id))
    return UUID(str(sandbox_id))


def run_check(
    conn: psycopg.Connection, deps: WorkerDeps, *, process: Callable[..., object] | None = None
) -> CheckResult:
    """One synthetic message through the real pipeline in the hidden sandbox. Never raises."""
    config = deps.config
    # No adversary call (it would spend tokens and proves nothing more) and no Slack prompt.
    worker = replace(deps, enqueue_adversary=None, enqueue_slack_prompt=None)
    try:
        sandbox_id = prepare_sandbox(conn, deps.memory, config)
        transaction_id = uuid.uuid4()
        with conn.transaction():
            row = conn.execute(
                "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
                " VALUES (%s, 'synthetic', %s, %s, 'external', %s) RETURNING message_id",
                (sandbox_id, AUTHOR_ID, config.monitoring.synthetic_message, transaction_id),
            ).fetchone()
        assert row is not None
        message_id = row[0]
        outcome = process_message(conn, message_id, worker)
    except Exception as exc:
        log.exception("synthetic: the check could not run")
        return CheckResult(False, f"error: {type(exc).__name__}")

    if outcome.status != "processed" or outcome.ghost_id is None:
        why = outcome.reason or outcome.status
        return CheckResult(False, f"message {outcome.status} ({why})", sandbox_id, message_id)
    try:
        reject_ghost(
            conn,
            sandbox_id,
            outcome.ghost_id,
            transaction_id=uuid.uuid4(),
            origin="system",
            actor_id=SYSTEM_ACTOR,
        )
    except Exception:
        # The next run wipes it; the pipeline itself worked.
        log.warning("synthetic: could not reject ghost %s", outcome.ghost_id, exc_info=True)
    return CheckResult(True, "ghost proposed", sandbox_id, message_id, outcome.ghost_id)


def check_and_record(
    conn: psycopg.Connection,
    deps: WorkerDeps,
    r: redis.Redis,
    alerter: Alerter,
    *,
    now: datetime | None = None,
) -> SyntheticState | None:
    """Run once under the Redis lock and record the outcome. None when another run holds it."""
    interval = deps.config.monitoring.synthetic_interval_seconds
    if not r.set(LOCK_KEY, "1", nx=True, ex=interval):
        log.info("synthetic: another check is running")
        return None
    try:
        result = run_check(conn, deps)
        state = record_outcome(
            r, deps.config.monitoring, alerter, ok=result.ok, detail=result.detail, now=now
        )
    finally:
        r.delete(LOCK_KEY)
    log.info(
        "synthetic: %s (%s); %d failure(s) in a row",
        "pass" if result.ok else "FAIL",
        result.detail,
        state.failures,
    )
    return state
