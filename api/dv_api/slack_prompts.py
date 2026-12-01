"""Slack review prompts: post one per ghost, ``chat.update`` it as the ghost changes (DV-045).

Contract: ``contracts/slack-contract.md`` ("Messages the app posts", "Review prompt", the
replacement table, "Error handling"), ``contracts/ghost-state-machine.md`` sections 2 and 7.

Only ghosts of the owner sandbox (:func:`dv_api.slack.owner_sandbox_id`) get a prompt, in
``config.slack.channel_id``.

* **Render from state.** :func:`render` builds the whole message (text, blocks, metadata) from the
  ghost row as it is now: pending (with the Hindsight match line, the adversary challenge once
  ``ghosts.adversary_challenge`` is filled, and the competing proposals) or resolved (the contract's
  replacement text, no buttons). Rendering never reads the clock, so the same state always renders
  the same message.
* **Sync.** :func:`sync_prompt` makes Slack match the render: ``chat.postMessage`` for a pending
  ghost with no prompt yet (``ghosts.slack_channel`` / ``ghosts.slack_prompt_ts`` are then stored),
  ``chat.update`` when the render differs from the last one sent (a digest kept in Redis). It is
  idempotent and safe to run any number of times, from anywhere.
* **Triggers.** The worker enqueues ``dv.slack_sync_prompt(ghost_id)`` right after the commit that
  created a Slack ghost, and the beat task ``dv.slack_sync_prompts`` (:func:`sync_owner_sandbox`)
  reconciles every pending or recently resolved ghost of the owner sandbox every
  :data:`SYNC_INTERVAL_SECONDS`. So approve, reject, expiry, the adversary challenge and competing
  changes reach Slack within one interval whichever code path made them, without those paths
  knowing about Slack. DV-050 enqueues ``dv.slack_sync_prompt`` after a Slack review for an
  immediate update.
* **Loop prevention.** Every post and update carries ``metadata.event_type = "delphi_message"``
  with ``origin = "system"``; ingest drops those (and the bot user) before anything is stored.
* **Errors.** Slack calls use a 5 second timeout and one retry; a 429 honors ``Retry-After`` once.
  A failure is logged, never raised into the worker, marks the health panel's Slack line degraded
  for :data:`FAILURE_FLAG_SECONDS`, and is retried by the sweep after :data:`RETRY_AFTER_FAILURE`.

The bot token comes only from the environment variable ``slack.bot_token_env`` names
(``SLACK_BOT_TOKEN``) and is never logged.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol
from uuid import UUID

import psycopg
import redis
from psycopg.rows import dict_row

from dv_api.config import Config
from dv_api.slack import DELPHI_EVENT_TYPE, owner_sandbox_id

log = logging.getLogger(__name__)

SLACK_API_BASE = "https://slack.com/api"
TIMEOUT_SECONDS = 5.0  # slack-contract.md "Error handling"
MAX_RETRY_AFTER_SECONDS = 30.0  # bound on one honored Retry-After

SYNC_TASK_NAME = "dv.slack_sync_prompt"  # args: [ghost_id]
SWEEP_TASK_NAME = "dv.slack_sync_prompts"  # no args; beat schedule
SYNC_INTERVAL_SECONDS = 5.0

# Resolved ghosts are reconciled for this long after resolving, then left alone.
RESOLVED_WINDOW_SECONDS = 3600
DIGEST_TTL_SECONDS = 2 * 86400
RETRY_AFTER_FAILURE = 60  # seconds a failed ghost is skipped by the sweep
FAILURE_FLAG_SECONDS = 600
FAILURE_FLAG_KEY = "dv:slack:prompt_failed"  # read by GET /health ("Slack prompt failed")

# Separate advisory lock class from the outbox's, keyed by ghost: one sync per ghost at a time.
_LOCK_CLASS = 0x44565350  # "DVSP"

ACTION_APPROVE = "ghost_approve"
ACTION_REJECT = "ghost_reject"

NO_LONGER_OPEN = (
    ":hourglass: This proposal is no longer open (expired, replaced, or the decision changed)."
)

_SLACK_USER = re.compile(r"^[UW][A-Z0-9]{2,}$")


# ---------------------------------------------------------------------------
# Slack Web API client (stdlib HTTP)
# ---------------------------------------------------------------------------


class SlackApiError(Exception):
    """A Slack call that failed after its retry, or answered ``ok: false``."""


class SlackApi(Protocol):
    def call(self, method: str, body: dict[str, Any]) -> dict[str, Any]: ...


class SlackWebClient:
    """``POST {base}/{method}`` with a JSON body and the bot token.

    Network errors, timeouts and 5xx get one retry. A 429 waits ``Retry-After`` (bounded) once and
    tries again; a second 429 gives up. ``ok: false`` is an error and is not retried.
    """

    def __init__(
        self,
        token: str,
        base_url: str = SLACK_API_BASE,
        timeout: float = TIMEOUT_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._token = token
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._sleep = sleep

    def call(self, method: str, body: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(body, separators=(",", ":")).encode()
        retried = rate_limited = False
        while True:
            request = urllib.request.Request(
                f"{self._base}/{method}",
                data=data,
                method="POST",
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "Authorization": f"Bearer {self._token}",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=self._timeout) as response:
                    answer = json.loads(response.read() or b"{}")
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and not rate_limited:
                    rate_limited = True
                    self._sleep(_retry_after(exc.headers.get("Retry-After")))
                    continue
                if exc.code >= 500 and not retried:
                    retried = True
                    continue
                raise SlackApiError(f"{method}: HTTP {exc.code}") from None
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                if not retried:
                    retried = True
                    continue
                raise SlackApiError(f"{method}: {type(exc).__name__}") from None
            if not isinstance(answer, dict) or not answer.get("ok"):
                error = answer.get("error") if isinstance(answer, dict) else "bad reply"
                raise SlackApiError(f"{method}: {error}")
            return answer


def _retry_after(value: str | None) -> float:
    try:
        return min(max(float(value or 1), 0.0), MAX_RETRY_AFTER_SECONDS)
    except ValueError:
        return 1.0


def bot_token(config: Config) -> str | None:
    """The bot token from the environment variable the config names. Never logged."""
    return os.environ.get(config.slack.bot_token_env) or None


def client_from_config(config: Config) -> SlackWebClient | None:
    """A client, or None when Slack is disabled or no token is set (the adapter is then off)."""
    token = bot_token(config)
    if not config.slack.enabled or token is None:
        return None
    return SlackWebClient(token)


# ---------------------------------------------------------------------------
# The ghost as the prompt shows it
# ---------------------------------------------------------------------------

PromptState = Literal["pending", "approved", "rejected", "closed"]


@dataclass(frozen=True)
class PromptView:
    ghost_id: str
    sandbox_id: UUID
    kind: str
    status: str
    target_decision_id: str | None
    target_title: str | None
    base_version: int | None
    base_text: str | None
    proposed_text: str
    proposed_title: str | None
    proposed_team: str | None
    confidence: float
    created_at: datetime
    expires_at: datetime
    author_id: str
    source: str
    adversary_challenge: str | None
    candidate_source: str | None
    candidate_matches: list[dict[str, Any]] | None
    resolved_by: str | None
    applied_decision_id: str | None
    applied_title: str | None
    applied_version: int | None
    rivals: tuple[str, ...]  # authors of the other pending ghosts on the same target
    transaction_id: UUID  # the proposing message's; the latest review's once reviewed
    slack_channel: str | None
    slack_prompt_ts: str | None

    @property
    def state(self) -> PromptState:
        if self.status == "pending":
            return "pending"
        if self.status == "approved":
            return "approved"
        if self.status == "rejected":
            return "rejected"
        return "closed"  # expired, lost_to_competing, target_moved


_VIEW_SQL = """
SELECT g.ghost_id, g.sandbox_id, g.kind::text AS kind, g.status::text AS status,
       g.target_decision_id, d.title AS target_title, g.base_version, bv.text AS base_text,
       g.proposed_text, g.proposed_title, g.proposed_team::text AS proposed_team, g.confidence,
       g.created_at, g.expires_at, m.author_id, m.source::text AS source,
       g.adversary_challenge, g.candidate_source, g.candidate_matches, g.resolved_by,
       av.decision_id AS applied_decision_id, ad.title AS applied_title,
       av.version AS applied_version,
       COALESCE(ra.transaction_id, m.transaction_id) AS transaction_id,
       g.slack_channel, g.slack_prompt_ts
FROM ghosts g
JOIN messages m ON m.message_id = g.message_id
LEFT JOIN decisions d ON d.sandbox_id = g.sandbox_id AND d.decision_id = g.target_decision_id
LEFT JOIN decision_versions bv ON bv.sandbox_id = g.sandbox_id
     AND bv.decision_id = g.target_decision_id AND bv.version = g.base_version
LEFT JOIN LATERAL (SELECT decision_id, version FROM decision_versions
     WHERE sandbox_id = g.sandbox_id AND ghost_id = g.ghost_id
     ORDER BY version DESC LIMIT 1) av ON true
LEFT JOIN decisions ad ON ad.sandbox_id = g.sandbox_id AND ad.decision_id = av.decision_id
LEFT JOIN LATERAL (SELECT transaction_id FROM review_actions
     WHERE sandbox_id = g.sandbox_id AND ghost_id = g.ghost_id AND g.status <> 'pending'
     ORDER BY id DESC LIMIT 1) ra ON true
WHERE g.ghost_id = %s
"""

_RIVALS_SQL = """
SELECT m.author_id, m.source::text FROM ghosts g JOIN messages m ON m.message_id = g.message_id
WHERE g.sandbox_id = %s AND g.target_decision_id = %s AND g.status = 'pending'
  AND g.kind IN ('revision', 'cancellation') AND g.ghost_id <> %s
ORDER BY g.created_at, g.ghost_id
"""


def load_view(conn: psycopg.Connection, ghost_id: str) -> PromptView | None:
    with conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute(_VIEW_SQL, (ghost_id,)).fetchone()
        if row is None:
            return None
        rivals: tuple[str, ...] = ()
        if row["status"] == "pending" and row["kind"] != "new_decision":
            rivals = tuple(
                mention(r["author_id"], r["source"])
                for r in cur.execute(
                    _RIVALS_SQL, (row["sandbox_id"], row["target_decision_id"], ghost_id)
                ).fetchall()
            )
    row["confidence"] = float(row["confidence"])
    return PromptView(rivals=rivals, **row)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def escape(text: str) -> str:
    """Slack mrkdwn control characters (user text must not become mentions or links)."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def mention(user_id: str | None, source: str = "slack") -> str:
    if user_id and source == "slack" and _SLACK_USER.match(user_id):
        return f"<@{user_id}>"
    return "someone in the observatory"


def _plain(text: str, limit: int = 150) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def metadata(transaction_id: UUID) -> dict[str, Any]:
    """The origin tag every post and update carries (slack-contract.md)."""
    return {
        "event_type": DELPHI_EVENT_TYPE,
        "event_payload": {"origin": "system", "transaction_id": str(transaction_id)},
    }


def _subject(v: PromptView) -> str:
    return (
        v.proposed_title or "a new decision" if v.kind == "new_decision" else v.target_title or ""
    )


def _header(v: PromptView) -> str:
    if v.kind == "new_decision":
        return f"Proposed decision: {_subject(v)}"
    if v.kind == "cancellation":
        return f"Proposed withdrawal: {_subject(v)}"
    return f"Proposed change: {_subject(v)}"


def _body(v: PromptView) -> str:
    if v.kind == "new_decision":
        team = f"\n*Team:* {v.proposed_team}" if v.proposed_team else ""
        return f"*Proposed:* {escape(v.proposed_text)}{team}"
    now = f"*Now (v{v.base_version}):* {escape(v.base_text or '')}"
    label = "Withdraw" if v.kind == "cancellation" else "Proposed"
    return f"{now}\n*{label} (v{(v.base_version or 0) + 1}):* {escape(v.proposed_text)}"


def hindsight_line(v: PromptView) -> str | None:
    """Which retrieval found the target: Hindsight recall, or the all-active fallback."""
    if v.candidate_source == "all_active":
        return "Hindsight recall had no match; matched against all active decisions"
    if v.candidate_source != "recall":
        return None
    matches = v.candidate_matches or []
    if v.kind == "new_decision":
        return f"Hindsight recall: {len(matches)} related decision(s), none revised"
    for m in matches:
        if m.get("decision_id") == v.target_decision_id:
            return (
                f"Hindsight match: {v.target_decision_id} (rank {m.get('rank')} of {len(matches)})"
            )
    return "Hindsight recall"


def _ttl_minutes(v: PromptView) -> int:
    return max(1, round((v.expires_at - v.created_at).total_seconds() / 60))


def render(v: PromptView) -> dict[str, Any]:
    """``text``, ``blocks`` and ``metadata`` for the prompt in its current state."""
    if v.state == "pending":
        return _render_pending(v)
    if v.state == "approved":
        if v.applied_decision_id is None:
            outcome = "."
        elif v.kind == "cancellation":
            outcome = f". {v.applied_title} is now withdrawn (v{v.applied_version})."
        else:
            outcome = f". {v.applied_title} is now v{v.applied_version}."
        text = f":white_check_mark: Approved by {mention(v.resolved_by)}{outcome}"
    elif v.state == "rejected":
        text = f":x: Rejected by {mention(v.resolved_by)}."
    else:
        text = NO_LONGER_OPEN
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"{escape(_header(v))}: {escape(_plain(v.proposed_text))}",
                }
            ],
        },
    ]
    return {"text": text, "blocks": blocks, "metadata": metadata(v.transaction_id)}


def _render_pending(v: PromptView) -> dict[str, Any]:
    header = _header(v)
    context = (
        f"Confidence {v.confidence:.2f}  •  expires in {_ttl_minutes(v)} min"
        f"  •  from {mention(v.author_id, v.source)}"
    )
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": _plain(header)}},
        {"type": "section", "text": {"type": "mrkdwn", "text": _body(v)}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": context}]},
    ]
    match = hindsight_line(v)
    if match:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": match}]})
    if v.rivals:
        names = ", ".join(v.rivals)
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f":twisted_rightwards_arrows: Competing with a proposal from {names}",
                },
            }
        )
    if v.adversary_challenge:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f":warning: *Adversary:* {escape(v.adversary_challenge)}",
                },
            }
        )
    blocks.append(actions_block(v.ghost_id))
    return {
        "text": f"Review: {header[0].lower()}{header[1:]}",
        "blocks": blocks,
        "metadata": metadata(v.transaction_id),
    }


def actions_block(ghost_id: str) -> dict[str, Any]:
    """Approve and Reject. ``block_id = ghost_{id}``, each button's ``value`` is the ghost ID."""
    return {
        "type": "actions",
        "block_id": f"ghost_{ghost_id}",
        "elements": [
            {
                "type": "button",
                "action_id": ACTION_APPROVE,
                "style": "primary",
                "value": ghost_id,
                "text": {"type": "plain_text", "text": "Approve"},
            },
            {
                "type": "button",
                "action_id": ACTION_REJECT,
                "style": "danger",
                "value": ghost_id,
                "text": {"type": "plain_text", "text": "Reject"},
            },
        ],
    }


def digest(message: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(message, sort_keys=True).encode()).hexdigest()


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------

SyncResult = Literal["posted", "updated", "unchanged", "skipped", "failed"]


def _digest_key(ghost_id: str) -> str:
    return f"dv:slack:prompt:{ghost_id}"


def _retry_key(ghost_id: str) -> str:
    return f"dv:slack:prompt_retry:{ghost_id}"


def sync_prompt(
    conn: psycopg.Connection,
    r: redis.Redis,
    slack: SlackApi,
    config: Config,
    ghost_id: str,
    owner_sandbox: UUID | None = None,
) -> SyncResult:
    """Make the ghost's Slack prompt match its state. ``conn`` must be idle autocommit.

    Never raises for a Slack failure. Skips ghosts outside the owner sandbox, a ghost another
    worker is syncing right now, and resolved ghosts that never got a prompt.
    """
    owner = owner_sandbox or owner_sandbox_id(conn, config)
    with conn.transaction():
        got = conn.execute(
            "SELECT pg_try_advisory_xact_lock(%s, hashtext(%s))", (_LOCK_CLASS, ghost_id)
        ).fetchone()
        if not got or not got[0]:
            return "skipped"
        view = load_view(conn, ghost_id)
        if view is None or owner is None or view.sandbox_id != owner:
            return "skipped"
        message = render(view)
        new_digest = digest(message)
        try:
            if view.slack_prompt_ts is None:
                if view.state != "pending":
                    return "skipped"  # nothing to post for a ghost that is already over
                answer = slack.call(
                    "chat.postMessage", {"channel": config.slack.channel_id, **message}
                )
                conn.execute(
                    "UPDATE ghosts SET slack_channel = %s, slack_prompt_ts = %s"
                    " WHERE ghost_id = %s AND slack_prompt_ts IS NULL",
                    (answer.get("channel") or config.slack.channel_id, answer["ts"], ghost_id),
                )
                result: SyncResult = "posted"
            else:
                if _stored_digest(r, ghost_id) == new_digest:
                    return "unchanged"
                slack.call(
                    "chat.update",
                    {"channel": view.slack_channel, "ts": view.slack_prompt_ts, **message},
                )
                result = "updated"
        except (SlackApiError, KeyError) as exc:
            log.error("slack: prompt for %s failed: %s", ghost_id, exc)
            _flag_failure(r, ghost_id)
            return "failed"
    _store_digest(r, ghost_id, new_digest)
    log.info("slack: prompt for %s %s (%s)", ghost_id, result, view.state)
    return result


def _stored_digest(r: redis.Redis, ghost_id: str) -> str | None:
    try:
        value = r.get(_digest_key(ghost_id))
    except redis.RedisError:
        return None  # an extra chat.update is harmless
    return value.decode() if isinstance(value, bytes) else value


def _store_digest(r: redis.Redis, ghost_id: str, value: str) -> None:
    try:
        r.set(_digest_key(ghost_id), value, ex=DIGEST_TTL_SECONDS)
        r.delete(_retry_key(ghost_id))
    except redis.RedisError:
        log.warning("slack: could not record the prompt digest for %s", ghost_id)


def _flag_failure(r: redis.Redis, ghost_id: str) -> None:
    try:
        r.set(FAILURE_FLAG_KEY, str(int(time.time())), ex=FAILURE_FLAG_SECONDS)
        r.set(_retry_key(ghost_id), "1", ex=RETRY_AFTER_FAILURE)
    except redis.RedisError:
        log.warning("slack: could not record the prompt failure for %s", ghost_id)


def ghosts_to_sync(conn: psycopg.Connection, sandbox_id: UUID) -> list[str]:
    """Pending ghosts, and ghosts with a prompt resolved in the last hour, oldest first."""
    rows = conn.execute(
        "SELECT ghost_id FROM ghosts WHERE sandbox_id = %s AND (status = 'pending'"
        " OR (slack_prompt_ts IS NOT NULL"
        "     AND resolved_at > now() - make_interval(secs => %s)))"
        " ORDER BY created_at, ghost_id",
        (sandbox_id, RESOLVED_WINDOW_SECONDS),
    ).fetchall()
    return [row[0] for row in rows]


def sync_owner_sandbox(
    conn: psycopg.Connection, r: redis.Redis, slack: SlackApi, config: Config
) -> dict[str, SyncResult]:
    """The beat sweep: sync every ghost of the owner sandbox that may need it."""
    owner = owner_sandbox_id(conn, config)
    if owner is None:
        return {}
    out: dict[str, SyncResult] = {}
    for ghost_id in ghosts_to_sync(conn, owner):
        try:
            if r.exists(_retry_key(ghost_id)):
                continue
        except redis.RedisError:
            pass
        out[ghost_id] = sync_prompt(conn, r, slack, config, ghost_id, owner)
    return out


def prompt_failed_recently(r: redis.Redis) -> bool:
    try:
        return bool(r.exists(FAILURE_FLAG_KEY))
    except redis.RedisError:
        return False
