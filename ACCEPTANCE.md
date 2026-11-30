# Acceptance Script

Three scripts. Script A is the day-14 launch test. Script B is the owner's live demo. Script C is the failure drills. Latency numbers are targets measured on the Contabo box with a handful of concurrent visitors.

## Latency budget

| Moment | p50 | p95 |
|---|---|---|
| Message sent → ghost visible in the graph | 3 s | 7 s |
| Approve click → graph shows the new version | 0.5 s | 1.5 s |
| Approve click → evidence panel filled (Hindsight consolidation) | 20 s | 60 s (then "evidence unavailable") |
| New visitor → sandbox ready | 2 s | 6 s |
| SSE reconnect → caught up | 1 s | 3 s |

## Script A: a stranger, unaided (the launch test)

Someone who has never seen the project opens the public URL on a laptop. Nobody explains anything. Pass means they complete steps 1 to 8 in under five minutes without asking a question.

1. The page loads with a populated graph (about 25 decisions across four teams, chains visible), a chat panel with suggested prompts, and a usage meter at zero.
2. They click the suggested prompt "Actually, let's push the launch back a month".
3. A faded, dashed ghost node appears linked to the "Public launch date" chain within the latency budget. The chat panel shows a pending item with a countdown and Approve and Reject buttons. The ghost may show a one-line challenge from the adversary.
4. They click Approve. The ghost becomes solid as version 4 of "Public launch date". The view jumps to it, and the timeline, evidence, people and supersession panels all show that decision.
5. The evidence panel says "gathering evidence", then fills with the quotes behind the chain within the budget.
6. They type their own loose revision, for example "let's raise the annual discount to 30 percent". It finds the right decision or produces a clearly labeled ghost.
7. They type chatter ("anyone want lunch?"). Nothing changes, and the chat says it did not look like a decision.
8. They notice the usage meter moved. They keep going until it shows a warning near the cap, and then a friendly "demo is at capacity" message instead of an error.

## Script B: the owner's live demo (two windows)

Slack on one side, `/live` on the other. Pass means every step works twice in a row.

1. Reset the Slack sandbox to the seed state (one command, `make reset-live`). The graph at `/live` matches the seed.
2. In Slack, type "Actually, let's push the launch back a month".
3. Within the budget a ghost appears at `/live`, and a Block Kit review prompt appears in the channel.
4. Click Approve in Slack. The prompt is replaced with "Approved by …". The graph at `/live` shows version 4 as solid and the view follows only if you did not have another decision selected (selected decision stays put, with the "new version available" badge).
5. Type a second conflicting revision from a second Slack account ("launch should move to April") before approving the first. Two competing ghosts appear, each prompt names the other. Approve one. The other fades with "lost to competing" in history.
6. Type "scrap the annual discount". Approve. The node stays, struck out, marked withdrawn, history intact.
7. Click Approve twice quickly on a prompt. One result, no duplicate change.
8. Post a message from the bot account manually (or let the review prompt post). Nothing is ingested.

## Script C: failure drills

Each drill has one action and one required outcome.

| Drill | Action | Required outcome |
|---|---|---|
| C1 | Stop the Hindsight container | Recall falls back to all-active candidates; ghosts still appear; a "memory layer is slow" badge shows; evidence says unavailable; no crash |
| C2 | Make the model provider return errors | Message shows "couldn't process, try again" with a retry button; entry in dead letters; meter not charged for the failure |
| C3 | Kill the API process mid-approve (after commit) | On restart the event is published once within 5 s; the client sees it once |
| C4 | Disconnect the browser for 30 s while events occur | On reconnect the graph catches up from Last-Event-ID with no duplicates and no gaps |
| C5 | Let a ghost sit for 10 minutes | It fades, history shows "expired, never reviewed", the graph is unchanged, approve now returns a conflict message |
| C6 | Send 9 qualifying messages without reviewing | The ninth is refused with a "review pending items first" reply and is not charged |
| C7 | Set the global daily cap to a tiny value | New messages get "demo is at capacity"; viewing and reviewing still work |
| C8 | Fail the synthetic check twice in a row | Alert fires; the public page switches to "demo is resting"; recovers automatically after a pass |
| C9 | Open the app in two browsers | Each has its own sandbox; changes in one never appear in the other |
| C10 | Clear cookies repeatedly | The per-IP new-session limit stops a fresh budget after 5 sessions in an hour |
| C11 | Paste 600 characters | Rejected immediately, no model call, no ledger row |
| C12 | Send the two injection cases (G24, G25) | Labeled not a decision; no system text appears in any reply; no state changed |

## Automated gates

These run in CI and block merges:

1. Drift test: code matches `openapi.yaml`, `events.schema.json`, `classifier.schema.json`, and `schema.sql`.
2. Golden suite (`seed/golden-cases.json`): classifier thresholds from its notes, run against the real model weekly and against recorded outputs on every PR.
3. Scenario suite S01 to S16 against a real Postgres and Redis, with Hindsight faked at the adapter boundary except in the nightly integration run.
4. Slack fixtures (`tests/slack/`): signature, redelivery, bot-authored event, double click.
