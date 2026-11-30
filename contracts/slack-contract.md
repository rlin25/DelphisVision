# Slack Contract

One Slack app, one channel, one fixed sandbox. The Slack adapter exists so the claim "plugs into where decisions already live" is true. It is deliberately thin and goes through the same ingest and review code as the simulated chat.

## Mapping

- The Slack workspace feeds exactly one sandbox, `config.slack.owner_demo_sandbox` (kind `slack`, no expiry, seeded like any other). It is the owner's side-by-side demo: Slack on the left, the observatory at `/live` on the right.
- Public visitors never touch Slack. Their front door is the simulated chat.
- Only `config.slack.channel_id` is honored. Events from any other channel are acknowledged and ignored.

## Slack app setup (human task)

- Bot scopes: `chat:write`, `channels:history` (or `groups:history` for a private channel), `channels:read`.
- Event subscription: `message.channels` (or `message.groups`).
- Interactivity: on, request URL `POST https://richardslin.com/delphisvision/api/v1/slack/interactivity`.
- Events request URL: `POST https://richardslin.com/delphisvision/api/v1/slack/events`.
- Install to the demo workspace, invite the bot to the one channel, copy the signing secret and bot token into the environment.

## Signature verification (both endpoints)

Reject with 401 unless valid:

- Headers `X-Slack-Request-Timestamp` and `X-Slack-Signature` present.
- Timestamp within `timestamp_tolerance_seconds` of now.
- `v0=` + HMAC-SHA256(signing secret, `v0:{timestamp}:{raw body}`) matches the signature (constant-time compare). Verify against the raw bytes, before any parsing.

## Events endpoint: `POST /v1/slack/events`

1. `type = url_verification` → respond `200` with `{"challenge": "<value>"}`.
2. `type = event_callback` → respond `200` immediately (Slack allows 3 seconds), do the work asynchronously.
3. Ignore, still returning 200:
   - `event.channel` is not the configured channel
   - `event.subtype` is present (edits, deletions, joins, bot posts, file shares). Only plain user messages are ingested in this version
   - `event.bot_id` is present or `event.user` equals the app's own bot user ID
   - `event.metadata.event_type = "delphi_message"` (our own posts, see below)
4. Otherwise build a `MessageIn`:
   - `source = slack`, `origin = external`
   - `author_id = event.user`, `channel_id = event.channel`, `text = event.text`, `slack_ts = event.ts`
   - `transaction_id = uuid5(DELPHI_NAMESPACE, "{team_id}:{event_id}")`

Slack redelivers events on slow responses (header `X-Slack-Retry-Num`). The deterministic `transaction_id` plus the unique `(sandbox_id, slack_ts)` index make redelivery harmless.

The Slack ID `U…` is mapped to a display name through a small `slack_users` map in the seed for the demo workspace. Unmapped users show as "Slack user".

## Messages the app posts

Every `chat.postMessage` and `chat.update` carries:

```json
"metadata": { "event_type": "delphi_message", "event_payload": { "origin": "system", "transaction_id": "<uuid>" } }
```

That is the origin tag for Slack. The ingest filter in step 3 above drops it, and the bot-user check drops it a second way.

### Review prompt (posted when a ghost is created)

```json
{
  "channel": "C0123456789",
  "text": "Review: proposed change to Public launch date",
  "blocks": [
    { "type": "header", "text": { "type": "plain_text", "text": "Proposed change: Public launch date" } },
    { "type": "section", "text": { "type": "mrkdwn",
        "text": "*Now (v3):* Public launch moved to Feb 24\n*Proposed (v4):* Public launch moved to March 10" } },
    { "type": "context", "elements": [
        { "type": "mrkdwn", "text": "Confidence 0.78  •  expires in 10 min  •  from <@U0123ABC>" } ] },
    { "type": "section", "text": { "type": "mrkdwn", "text": ":warning: *Adversary:* This conflicts with the SSO scope cut." } },
    { "type": "actions", "block_id": "ghost_gh_ab12cd34ef56", "elements": [
        { "type": "button", "action_id": "ghost_approve", "style": "primary", "value": "gh_ab12cd34ef56",
          "text": { "type": "plain_text", "text": "Approve" } },
        { "type": "button", "action_id": "ghost_reject", "style": "danger", "value": "gh_ab12cd34ef56",
          "text": { "type": "plain_text", "text": "Reject" } } ] }
  ],
  "metadata": { "event_type": "delphi_message", "event_payload": { "origin": "system", "transaction_id": "..." } }
}
```

The adversary block is added by `chat.update` when the challenge arrives (it can lag the prompt by a few seconds). Competing ghosts each get their own prompt, and each prompt names the other ("Competing with a proposal from …").

The Slack message `ts` and `channel` are stored on the ghost so the prompt can be updated later (add a `slack_prompt_ts` column in the build if the factory prefers; the contract only requires that the app can find the prompt again).

## Interactivity endpoint: `POST /v1/slack/interactivity`

Body is `application/x-www-form-urlencoded` with one field, `payload`, a JSON string. Verify the signature on the raw body first.

Handle `type = block_actions` only. For `actions[0]`:

| `action_id` | Behavior |
|---|---|
| `ghost_approve` | `POST /reviews/{value}` internally with `action=approve`, `origin=external` |
| `ghost_reject` | same with `action=reject` |

- `actor_id = payload.user.id`
- `transaction_id = uuid5(DELPHI_NAMESPACE, "{team_id}:{payload.container.message_ts}:{action_id}:{user.id}")`, so a double click is one action. Any user in the channel may review; the actor is recorded.
- Respond `200` empty within 3 seconds. Do the review work asynchronously.
- Replace the prompt by `chat.update` (or POST to `response_url`) so the buttons disappear:

| Result | Replacement text |
|---|---|
| applied | ":white_check_mark: Approved by <@U…>. Public launch date is now v4." |
| reject | ":x: Rejected by <@U…>." |
| `conflict`, `expired`, `target_moved`, `lost_to_competing` | ":hourglass: This proposal is no longer open (expired, replaced, or the decision changed)." |

## Error handling

- Slack API calls (`chat.postMessage`, `chat.update`) use a 5 second timeout and one retry. Failure to post a prompt does not fail the message: the ghost still exists in the observatory, the failure is logged, and the health panel shows "Slack prompt failed".
- A 429 from Slack honors `Retry-After` once, then gives up.
- Slack token or signing secret invalid at startup → the adapter disables itself and the health panel says so. The sim chat is unaffected.

## Local testing

The factory tests the adapter with recorded fixtures (a signed `url_verification`, a plain message event, a bot-authored event, a redelivered event, a signed `block_actions` payload) in `tests/slack/`. Signature verification has its own tests: valid, wrong secret, stale timestamp, tampered body.
