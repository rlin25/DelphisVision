"""Slack button callbacks: ``POST /v1/slack/interactivity`` (DV-050).

Contract: ``contracts/slack-contract.md`` ("Interactivity endpoint", the replacement table),
``contracts/ghost-state-machine.md`` sections 3, 4 and 7 (review idempotency).

* **Signature.** Checked on the raw form body with DV-044's :func:`dv_api.slack.verify_signature`
  before anything is parsed; a bad, stale or unsigned request answers 401.
* **Parse.** The body is ``application/x-www-form-urlencoded`` with one field, ``payload``, holding
  JSON. Only ``type = block_actions`` with ``actions[0].action_id`` ``ghost_approve`` or
  ``ghost_reject`` (the buttons DV-045 renders) does anything. Everything else, and clicks from a
  channel other than ``slack.channel_id``, is acknowledged and ignored.
* **Ack first.** The answer is ``200`` with an empty body at once (Slack allows 3 seconds). The
  review runs after the response is sent.
* **Review.** The same code as ``POST /reviews/{ghost_id}`` (DV-043):
  :func:`dv_api.review.approve_ghost` or :func:`dv_api.review.reject_review`, in the owner sandbox
  (:func:`dv_api.slack.owner_sandbox_id`), ``origin = external``, ``source = slack``,
  ``actor_id = payload.user.id``. The ``transaction_id`` is
  ``uuid5(DELPHI_NAMESPACE, "{team_id}:{container.message_ts}:{action_id}:{user.id}")``, so a
  double click, or Slack resending the callback, is one review: the repeat returns the first
  result and changes nothing.
* **Prompt replacement.** After the review, ``dv.slack_sync_prompt(ghost_id)`` is queued so
  DV-045's :func:`dv_api.slack_prompts.sync_prompt` ``chat.update`` s the prompt right away with the
  contract's replacement text (approved, rejected, or no longer open) and no buttons. Approve also
  queues it for competing ghosts it resolved. The DV-045 beat sweep covers a failed enqueue.
"""

import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import parse_qs

import redis
from fastapi import APIRouter, BackgroundTasks, Request, Response
from fastapi.concurrency import run_in_threadpool

from dv_api.config import Config
from dv_api.db import connect
from dv_api.review import (
    GhostNotFound,
    PromptSyncEnqueuer,
    RetainEnqueuer,
    ReviewOutcome,
    approve_ghost,
    enqueue_retain_version,
    enqueue_slack_prompt_sync,
    reject_review,
)
from dv_api.slack import DELPHI_NAMESPACE, owner_sandbox_id, signing_secret, verify_signature
from dv_api.slack_prompts import ACTION_APPROVE, ACTION_REJECT

log = logging.getLogger(__name__)

router = APIRouter()

ACTIONS: dict[str, Literal["approve", "reject"]] = {
    ACTION_APPROVE: "approve",
    ACTION_REJECT: "reject",
}


@dataclass(frozen=True)
class SlackReview:
    """One button click, mapped to a review action."""

    ghost_id: str
    action: Literal["approve", "reject"]
    actor_id: str
    transaction_id: uuid.UUID


def review_transaction_id(team_id: str, message_ts: str, action_id: str, user_id: str) -> uuid.UUID:
    """slack-contract.md: one ID per (prompt, button, user), so a double click is one action."""
    return uuid.uuid5(DELPHI_NAMESPACE, f"{team_id}:{message_ts}:{action_id}:{user_id}")


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def parse_payload(body: bytes) -> dict[str, Any] | None:
    """The JSON object in the form field ``payload``, or None."""
    try:
        fields = parse_qs(body.decode("utf-8"), strict_parsing=False)
        payload = json.loads(fields["payload"][0])
    except (UnicodeDecodeError, KeyError, IndexError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def to_review(payload: dict[str, Any], config: Config) -> SlackReview | None:
    """The review a ``block_actions`` payload asks for, or None when the contract says ignore."""
    if payload.get("type") != "block_actions":
        return None
    actions = payload.get("actions")
    if not isinstance(actions, list) or not actions or not isinstance(actions[0], dict):
        return None
    first = actions[0]
    action_id = _str(first.get("action_id"))
    if action_id not in ACTIONS:
        return None
    ghost_id = _str(first.get("value"))
    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    team = payload.get("team") if isinstance(payload.get("team"), dict) else {}
    container = payload.get("container") if isinstance(payload.get("container"), dict) else {}
    channel = payload.get("channel") if isinstance(payload.get("channel"), dict) else {}
    user_id = _str(user.get("id"))
    team_id = _str(team.get("id")) or _str(user.get("team_id"))
    message_ts = _str(container.get("message_ts"))
    channel_id = _str(channel.get("id")) or _str(container.get("channel_id"))
    if not ghost_id or not user_id or not team_id or not message_ts:
        log.info("slack: ignoring a %s click without ghost, user, team or message ts", action_id)
        return None
    if channel_id is not None and channel_id != config.slack.channel_id:
        log.info("slack: ignoring a %s click from channel %s", action_id, channel_id)
        return None
    return SlackReview(
        ghost_id=ghost_id,
        action=ACTIONS[action_id],
        actor_id=user_id,
        transaction_id=review_transaction_id(team_id, message_ts, action_id, user_id),
    )


def apply_review(
    review: SlackReview,
    config: Config,
    *,
    publisher: redis.Redis | None = None,
    enqueue_retain: RetainEnqueuer | None = None,
    enqueue_prompt_sync: PromptSyncEnqueuer | None = None,
) -> ReviewOutcome | None:
    """Run the review in the owner sandbox and queue the prompt replacement. Never raises."""
    try:
        with connect(autocommit=True) as conn:
            sandbox_id = owner_sandbox_id(conn, config)
            if sandbox_id is None:
                log.error("slack: owner sandbox is not provisioned; %s dropped", review.ghost_id)
                return None
            if review.action == "approve":
                outcome = approve_ghost(
                    conn,
                    sandbox_id,
                    review.ghost_id,
                    transaction_id=review.transaction_id,
                    actor_id=review.actor_id,
                    origin="external",
                    source="slack",
                    redis_client=publisher,
                    enqueue_retain=enqueue_retain,
                    enqueue_prompt_sync=enqueue_prompt_sync,
                )
            else:
                outcome = reject_review(
                    conn,
                    sandbox_id,
                    review.ghost_id,
                    transaction_id=review.transaction_id,
                    actor_id=review.actor_id,
                    origin="external",
                    redis_client=publisher,
                    enqueue_prompt_sync=enqueue_prompt_sync,
                )
    except GhostNotFound:
        log.warning("slack: %s on unknown ghost %s", review.action, review.ghost_id)
        return None
    except Exception:
        log.exception("slack: %s of %s failed", review.action, review.ghost_id)
        return None
    log.info(
        "slack: %s of %s by %s -> %s%s",
        review.action,
        review.ghost_id,
        review.actor_id,
        outcome.result,
        " (duplicate)" if outcome.duplicate else "",
    )
    # A first review that did not move this ghost (it was already over: a 409 result) still gets
    # its prompt redrawn now, so the buttons go away. A repeat changes nothing and queues nothing.
    if (
        enqueue_prompt_sync is not None
        and not outcome.duplicate
        and review.ghost_id not in outcome.resolved
    ):
        try:
            enqueue_prompt_sync(review.ghost_id)
        except Exception:
            log.exception("slack: prompt sync enqueue failed for %s", review.ghost_id)
    return outcome


_FORM_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "application/x-www-form-urlencoded": {
                "schema": {
                    "type": "object",
                    "required": ["payload"],
                    "properties": {"payload": {"type": "string"}},
                }
            }
        },
    }
}


@router.post(
    "/slack/interactivity",
    response_class=Response,
    responses={401: {"description": "Bad or stale signature"}},
    openapi_extra=_FORM_BODY,
)
async def slack_interactivity(request: Request, background: BackgroundTasks) -> Response:
    state = request.app.state
    config: Config = state.config
    body = await request.body()
    if not verify_signature(
        signing_secret(config), request.headers, body, config.slack.timestamp_tolerance_seconds
    ):
        return Response(status_code=401)
    if not config.slack.enabled:
        return Response(status_code=200)
    payload = parse_payload(body)
    review = to_review(payload, config) if payload is not None else None
    if review is not None:
        # Runs after the empty 200 is sent, so Slack's 3 second budget never waits on Postgres.
        background.add_task(
            run_in_threadpool,
            apply_review,
            review,
            config,
            publisher=getattr(state, "publisher", None),
            enqueue_retain=getattr(state, "enqueue_retain", enqueue_retain_version),
            enqueue_prompt_sync=getattr(state, "enqueue_prompt_sync", enqueue_slack_prompt_sync),
        )
    return Response(status_code=200)
