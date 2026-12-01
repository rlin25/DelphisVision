"""Build the signed Slack fixtures in ``tests/slack/fixtures/`` (slack-contract.md, Local testing).

The Slack app does not exist yet (DV-002), so these are shaped like Slack's documented payloads and
signed with :data:`TEST_SIGNING_SECRET`, a test-only value that is not a real secret. Each fixture
holds the exact raw body and the headers Slack would send, so the endpoint verifies the bytes as
they are on disk.

Regenerate with ``python tests/slack/make_fixtures.py`` (deterministic output).
"""

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from dv_api.slack import sign

TEST_SIGNING_SECRET = "dv-test-signing-secret-not-real"
TIMESTAMP = 1796169600  # 2026-12-02T00:00:00Z, the pinned SEED_CLOCK date
CHANNEL = "C0TEST"  # tests/config_values.py SLACK_CHANNEL_ID
OTHER_CHANNEL = "C0OTHER"
TEAM = "T0TEST"
APP = "A0TEST"
BOT_USER = "U0DELPHIBOT"
BOT_ID = "B0DELPHIBOT"
HUMAN = "U0123ABC"

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _callback(event_id: str, event: dict[str, Any]) -> dict[str, Any]:
    return {
        "token": "legacy-verification-token-unused",
        "team_id": TEAM,
        "api_app_id": APP,
        "event": event,
        "type": "event_callback",
        "event_id": event_id,
        "event_time": TIMESTAMP - 1,
        "authorizations": [
            {
                "enterprise_id": None,
                "team_id": TEAM,
                "user_id": BOT_USER,
                "is_bot": True,
                "is_enterprise_install": False,
            }
        ],
        "is_ext_shared_channel": False,
        "event_context": f"4-{event_id}",
    }


def _message(text: str, ts: str, **extra: object) -> dict[str, Any]:
    return {
        "type": "message",
        "channel": CHANNEL,
        "user": HUMAN,
        "text": text,
        "ts": ts,
        "event_ts": ts,
        "channel_type": "channel",
        "client_msg_id": "6f1e3b6a-2a4d-4f6e-9a55-0d6c2c3e1a01",
        **extra,
    }


PLAIN = _message("Actually, let's push the launch back a month", "1796169599.000100")

OUR_METADATA = {
    "event_type": "delphi_message",
    "event_payload": {"origin": "system", "transaction_id": "0b9c6f4e-3e57-4a77-8f0f-0f5d7f1c2a10"},
}

BLOCK_ACTIONS = {
    "type": "block_actions",
    "user": {"id": HUMAN, "username": "owner", "team_id": TEAM},
    "api_app_id": APP,
    "team": {"id": TEAM, "domain": "delphi-demo"},
    "container": {
        "type": "message",
        "message_ts": "1796169601.000200",
        "channel_id": CHANNEL,
        "is_ephemeral": False,
    },
    "channel": {"id": CHANNEL, "name": "decisions"},
    "response_url": "https://hooks.slack.test/actions/T0TEST/1/abc",
    "actions": [
        {
            "type": "button",
            "action_id": "ghost_approve",
            "block_id": "ghost_gh_ab12cd34ef56",
            "value": "gh_ab12cd34ef56",
            "style": "primary",
            "text": {"type": "plain_text", "text": "Approve"},
            "action_ts": "1796169602.000300",
        }
    ],
}

# The same prompt's Reject button, clicked by a second reviewer.
BLOCK_ACTIONS_REJECT = {
    **BLOCK_ACTIONS,
    "user": {"id": "U0456DEF", "username": "reviewer", "team_id": TEAM},
    "actions": [
        {
            **BLOCK_ACTIONS["actions"][0],
            "action_id": "ghost_reject",
            "style": "danger",
            "text": {"type": "plain_text", "text": "Reject"},
            "action_ts": "1796169602.000400",
        }
    ],
}

# name -> (description, payload, extra headers). JSON bodies unless the payload is a str.
CASES: dict[str, tuple[str, Any, dict[str, str]]] = {
    "url_verification": (
        "Slack checking the Events request URL",
        {
            "token": "legacy-verification-token-unused",
            "challenge": "3eZbrw1aBm2rZgRNFdxV2595E9CY3gmdALWMmHkvFXO7tYXAYM8P",
            "type": "url_verification",
        },
        {},
    ),
    "message_plain": (
        "A plain user message in the configured channel: ingested",
        _callback("Ev0PLAIN0001", PLAIN),
        {},
    ),
    "message_redelivered": (
        "Slack redelivering message_plain after a slow answer: same event, retry headers",
        _callback("Ev0PLAIN0001", PLAIN),
        {"X-Slack-Retry-Num": "1", "X-Slack-Retry-Reason": "http_timeout"},
    ),
    "message_bot": (
        "A message posted by an app (bot_id and subtype bot_message): ignored",
        _callback(
            "Ev0BOT000001",
            _message(
                "Deploy finished", "1796169599.000200", subtype="bot_message", bot_id="B0OTHER"
            ),
        ),
        {},
    ),
    "message_self": (
        "Our own review prompt coming back: our bot user, our bot_id and delphi_message metadata",
        _callback(
            "Ev0SELF00001",
            _message(
                "Review: proposed change to Public launch date",
                "1796169599.000300",
                user=BOT_USER,
                bot_id=BOT_ID,
                app_id=APP,
                metadata=OUR_METADATA,
            ),
        ),
        {},
    ),
    "message_self_user_only": (
        "A message from the app's own bot user without bot_id or metadata: ignored by user ID",
        _callback(
            "Ev0SELF00002",
            _message("Proposed change: Public launch date", "1796169599.000400", user=BOT_USER),
        ),
        {},
    ),
    "message_metadata_only": (
        "A message carrying our delphi_message metadata from another user ID: ignored",
        _callback(
            "Ev0META00001",
            _message(
                "Proposed change: Public launch date", "1796169599.000450", metadata=OUR_METADATA
            ),
        ),
        {},
    ),
    "message_edited": (
        "An edit of message_plain (subtype message_changed): ignored",
        _callback(
            "Ev0EDIT00001",
            {
                "type": "message",
                "subtype": "message_changed",
                "channel": CHANNEL,
                "hidden": True,
                "ts": "1796169599.000500",
                "event_ts": "1796169599.000500",
                "message": {**PLAIN, "text": "Actually, let's push the launch back two months"},
                "previous_message": PLAIN,
                "channel_type": "channel",
            },
        ),
        {},
    ),
    "message_other_channel": (
        "A plain user message in a channel that is not slack.channel_id: ignored",
        _callback(
            "Ev0OTHER0001",
            _message(
                "Actually, let's push the launch back a month",
                "1796169599.000600",
                channel=OTHER_CHANNEL,
            ),
        ),
        {},
    ),
    "block_actions": (
        "An Approve click on a review prompt (interactivity endpoint, DV-050)",
        "payload=" + json.dumps(BLOCK_ACTIONS, separators=(",", ":")),
        {"Content-Type": "application/x-www-form-urlencoded"},
    ),
    "block_actions_reject": (
        "A Reject click on the same review prompt by another user (interactivity endpoint, DV-050)",
        "payload=" + json.dumps(BLOCK_ACTIONS_REJECT, separators=(",", ":")),
        {"Content-Type": "application/x-www-form-urlencoded"},
    ),
}


def build(name: str) -> dict[str, Any]:
    description, payload, extra = CASES[name]
    if isinstance(payload, str):
        key, _, value = payload.partition("=")
        body = urlencode({key: value})
    else:
        body = json.dumps(payload, separators=(",", ":"))
    timestamp = str(TIMESTAMP)
    headers = {
        "Content-Type": "application/json",
        "X-Slack-Request-Timestamp": timestamp,
        "X-Slack-Signature": sign(TEST_SIGNING_SECRET, timestamp, body.encode()),
        **extra,
    }
    return {"description": description, "headers": headers, "body": body}


def main() -> None:
    FIXTURES.mkdir(exist_ok=True)
    for name in CASES:
        text = json.dumps(build(name), indent=2, ensure_ascii=False) + "\n"
        (FIXTURES / f"{name}.json").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
