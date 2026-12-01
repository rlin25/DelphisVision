"""Slack Events API adapter: ``POST /v1/slack/events`` (DV-044).

Contract: ``contracts/slack-contract.md`` (signature verification, events endpoint),
``contracts/ghost-state-machine.md`` section 7 (origin and idempotency), ``contracts/config.yaml``
(``slack``).

* **Signature.** Checked on the raw body before anything is parsed. A missing or stale timestamp,
  a bad signature, or no signing secret in the environment answers 401.
* **url_verification** answers the challenge.
* **event_callback** answers 200 at once (Slack allows 3 seconds). Filtering and the insert run
  after the response is sent. Events that are not plain user messages in the one configured
  channel, are from a bot or the app's own bot user, or carry our ``delphi_message`` metadata are
  ignored.
* **Ingest.** A kept event becomes a :class:`~dv_api.messages.MessageIn` in the owner sandbox
  (:func:`owner_sandbox_id`) through :func:`~dv_api.messages.insert_message`, and is enqueued like
  ``POST /messages``. ``transaction_id = uuid5(DELPHI_NAMESPACE, "{team_id}:{event_id}")`` plus the
  ``(sandbox_id, slack_ts)`` index make Slack's redeliveries harmless.

The owner sandbox is the one ``kind = 'slack'`` sandbox whose ``bank_id`` is
``hindsight.bank_prefix + slack.owner_demo_sandbox`` (``dv-slack-live``). It never expires and is
built (and reset) from the seed by ``make reset-live`` (DV-083). Until it exists, events are
acknowledged and logged, not stored.
"""

import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from collections.abc import Mapping
from typing import Any

import psycopg
from fastapi import APIRouter, BackgroundTasks, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from dv_api.config import Config
from dv_api.db import connect
from dv_api.enqueue import Enqueuer, enqueue_process_message
from dv_api.messages import Ingested, MessageIn, insert_message
from dv_api.usage import global_state

log = logging.getLogger(__name__)

# The namespace slack-contract.md calls DELPHI_NAMESPACE (ghost-state-machine.md: NAMESPACE). Fixed
# forever: changing it would make every Slack redelivery look new. The interactivity handler
# (DV-050) derives its transaction IDs from the same value.
DELPHI_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://richardslin.com/delphisvision")

# Slack message metadata on everything the app posts (slack-contract.md, "Messages the app posts").
DELPHI_EVENT_TYPE = "delphi_message"

router = APIRouter()

# Seconds since the epoch; tests replace it to check recorded fixtures against their own time.
clock = time.time


# ---------------------------------------------------------------------------
# Signature verification (both Slack endpoints)
# ---------------------------------------------------------------------------


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """The ``X-Slack-Signature`` value for a body: ``v0=`` + HMAC-SHA256 of ``v0:{ts}:{body}``."""
    base = b"v0:" + timestamp.encode() + b":" + body
    return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()


def verify_signature(
    secret: str | None,
    headers: Mapping[str, str],
    body: bytes,
    tolerance_seconds: int,
    now: float | None = None,
) -> bool:
    """Whether a request really came from Slack, judged on the raw body bytes."""
    if not secret:
        return False
    timestamp = headers.get("x-slack-request-timestamp")
    signature = headers.get("x-slack-signature")
    if not timestamp or not signature:
        return False
    try:
        sent = int(timestamp)
    except ValueError:
        return False
    now = clock() if now is None else now
    if abs(now - sent) > tolerance_seconds:
        return False
    return hmac.compare_digest(sign(secret, timestamp, body), signature)


def signing_secret(config: Config) -> str | None:
    """The signing secret from the environment variable the config names. Never logged."""
    return os.environ.get(config.slack.signing_secret_env) or None


# ---------------------------------------------------------------------------
# Filtering and mapping
# ---------------------------------------------------------------------------


def transaction_id(team_id: str, event_id: str) -> uuid.UUID:
    return uuid.uuid5(DELPHI_NAMESPACE, f"{team_id}:{event_id}")


def _bot_user_ids(payload: Mapping[str, Any]) -> set[str]:
    """The app's own bot user, from the ``authorizations`` Slack sends with every event."""
    ids = set()
    for auth in payload.get("authorizations") or []:
        if isinstance(auth, dict) and auth.get("is_bot") and isinstance(auth.get("user_id"), str):
            ids.add(auth["user_id"])
    return ids


def to_message(payload: Mapping[str, Any], config: Config) -> MessageIn | None:
    """The message to ingest for an ``event_callback``, or None when the contract says ignore."""
    event = payload.get("event")
    if not isinstance(event, dict):
        return None
    reason = _ignore_reason(payload, event, config)
    if reason is not None:
        log.info("slack: ignoring event %s (%s)", payload.get("event_id"), reason)
        return None
    return MessageIn(
        source="slack",
        origin="external",
        author_id=event["user"],
        channel_id=event["channel"],
        text=event["text"],
        slack_ts=event["ts"],
        transaction_id=transaction_id(str(payload["team_id"]), str(payload["event_id"])),
    )


def _ignore_reason(
    payload: Mapping[str, Any], event: Mapping[str, Any], config: Config
) -> str | None:
    if event.get("type") != "message":
        return "not a message"
    if event.get("channel") != config.slack.channel_id:
        return "other channel"
    if event.get("subtype") is not None:
        return f"subtype {event.get('subtype')}"
    if event.get("bot_id") is not None:
        return "bot message"
    metadata = event.get("metadata")
    if isinstance(metadata, dict) and metadata.get("event_type") == DELPHI_EVENT_TYPE:
        return "our own post"
    user = event.get("user")
    if not isinstance(user, str) or not user:
        return "no user"
    if user in _bot_user_ids(payload):
        return "our own bot user"
    text = event.get("text")
    if not isinstance(text, str) or not text.strip():
        return "no text"
    if len(text) > config.classifier.max_message_chars:
        return "over max_message_chars"
    if not isinstance(event.get("ts"), str) or not event["ts"]:
        return "no ts"
    if not payload.get("team_id") or not payload.get("event_id"):
        return "no team_id or event_id"
    return None


# ---------------------------------------------------------------------------
# Owner sandbox and ingest
# ---------------------------------------------------------------------------


def owner_bank_id(config: Config) -> str:
    return f"{config.hindsight.bank_prefix}{config.slack.owner_demo_sandbox}"


def owner_sandbox_id(conn: psycopg.Connection, config: Config) -> uuid.UUID | None:
    """The fixed sandbox Slack feeds and ``/live`` shows, if it has been built and is ready."""
    row = conn.execute(
        "SELECT sandbox_id FROM sandboxes"
        " WHERE bank_id = %s AND kind = 'slack' AND state = 'ready'",
        (owner_bank_id(config),),
    ).fetchone()
    return row[0] if row else None


def _store(msg: MessageIn, config: Config) -> Ingested | None:
    with connect(autocommit=True) as conn:
        sandbox_id = owner_sandbox_id(conn, config)
        if sandbox_id is None:
            log.error(
                "slack: owner sandbox %r is not provisioned (run make reset-live); message dropped",
                owner_bank_id(config),
            )
            return None
        if global_state(conn, config.budget) == "at_capacity":
            # ghost-state-machine.md section 1 step 3 covers Slack events too: the daily cap
            # refuses new messages. The chat reply is the review prompt poster's (DV-045).
            log.warning("slack: demo is at capacity for today; message %s dropped", msg.slack_ts)
            return None
        return insert_message(conn, sandbox_id, msg, config.sandbox.idle_ttl_seconds)


def ingest(msg: MessageIn, config: Config, enqueue: Enqueuer) -> Ingested | None:
    """Store a Slack message in the owner sandbox and queue it. Never raises."""
    try:
        ingested = _store(msg, config)
    except Exception:
        log.exception("slack: storing message %s failed", msg.slack_ts)
        return None
    if ingested is None or not ingested.created:
        return ingested
    try:
        enqueue(ingested.message.message_id)
    except Exception:
        # The row is committed and stays queued; the worker's sweep picks it up (DV-033).
        log.exception("slack: enqueue failed for %s", ingested.message.message_id)
    return ingested


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------

_JSON_OBJECT_BODY = {
    "requestBody": {
        "required": True,
        "content": {"application/json": {"schema": {"type": "object"}}},
    }
}


@router.post(
    "/slack/events",
    response_class=Response,
    responses={401: {"description": "Bad or stale signature"}},
    openapi_extra=_JSON_OBJECT_BODY,
)
async def slack_events(request: Request, background: BackgroundTasks) -> Response:
    state = request.app.state
    config: Config = state.config
    body = await request.body()
    if not verify_signature(
        signing_secret(config), request.headers, body, config.slack.timestamp_tolerance_seconds
    ):
        return Response(status_code=401)

    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return Response(status_code=200)

    if payload.get("type") == "url_verification":
        return JSONResponse({"challenge": payload.get("challenge")})
    if payload.get("type") != "event_callback" or not config.slack.enabled:
        return Response(status_code=200)

    msg = to_message(payload, config)
    if msg is not None:
        enqueue: Enqueuer = getattr(state, "enqueue_message", enqueue_process_message)
        # Runs after the 200 is sent, so Slack's 3 second budget never waits on Postgres.
        background.add_task(run_in_threadpool, ingest, msg, config, enqueue)
    return Response(status_code=200)
