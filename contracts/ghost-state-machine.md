# Ghost State Machine and Write Rules

This file is the single source for how a message becomes a ghost, how a ghost becomes a graph change, and which write wins when things collide. Workers, the review endpoint and the Slack interactivity handler all call the same functions built from it. Table and column names refer to `schema.sql`.

## 1. Message processing

```
POST /messages (or Slack event)
  1. origin = system            → 204, nothing stored
  2. text longer than config.classifier.max_message_chars → 413, nothing stored
  3. rate limit or budget       → 429 (daily cap: "demo is at capacity")
  4. INSERT messages (status=queued) ON CONFLICT (sandbox_id, transaction_id) DO NOTHING
        conflict → 200 with the existing message, stop (idempotent)
  5. enqueue Celery task process_message(message_id)

process_message
  a. status = processing
  b. candidates = recall (k=3) → resolve against Postgres, keep status='active' only
        recall fails / times out / resolves nothing → candidates = all active (max 40)
  c. classifier call (one call) → schema-validated output; anything else → not_decision
  d. confidence < floor, or label = not_decision → status = dropped, label stored, chat reply "Nothing here looked like a decision."
  e. revision / cancellation: target must be in candidates and active, else treat as not_decision
  f. pending ghosts for the sandbox >= max_pending_ghosts_per_sandbox → status = dropped, chat reply asking to review first, NOT counted in the meter
  g. create the ghost (section 2) and emit ghost.proposed (and ghost.competing if needed)
  h. enqueue adversary_challenge(ghost_id) if enabled
  i. status = processed; ledger rows written; usage.updated emitted
  any exception after one retry → status = failed, dead_letters row, message.failed emitted, ledger counted = false
```

## 2. Ghost lifecycle

States: `pending`, `approved`, `rejected`, `expired`, `lost_to_competing`, `target_moved`. Only `pending` is live. Every other state is terminal.

| From | To | Trigger | Event emitted |
|---|---|---|---|
| (none) | pending | classifier result accepted | `ghost.proposed` |
| pending | approved | approve, all checks pass | `decision.created` / `decision.revised` / `decision.withdrawn` |
| pending | rejected | reject | `ghost.rejected` reason `rejected` |
| pending | expired | `expires_at` passed | `ghost.expired` reason `expired_never_reviewed` |
| pending | lost_to_competing | a competing ghost on the same target was approved | `ghost.rejected` reason `lost_to_competing` |
| pending | target_moved | approve attempted but `base_version` no longer matches | `ghost.rejected` reason `target_moved` |

On creation: `base_version` = the target's `current_version` right now, `expires_at` = now + `review.ghost_ttl_seconds`, `confidence` from the classifier, `proposed_text` from the classifier `statement`. For `new_decision`, also `proposed_title` and `proposed_team`.

### Competing ghosts

Competition is computed, not stored: two or more pending ghosts of kind `revision` or `cancellation` with the same `target_decision_id`. On creation of a second one:

- emit `ghost.competing` for every ghost in the group, each with `competing_with` listing the others
- when a group falls back to one pending ghost (the others rejected, expired or lost), emit `ghost.competing` again with an empty `competing_with` for the survivor

A `new_decision` ghost never competes.

## 3. Approve (the critical transaction)

Lock order is always **ghost row, then decision row**. That order plus the version check makes concurrent approvals safe.

```sql
BEGIN;

-- 1. idempotency: a repeated transaction_id returns the earlier result
INSERT INTO review_actions (sandbox_id, ghost_id, transaction_id, action, actor_id, origin, result)
VALUES (:sbx, :ghost, :txn, 'approve', :actor, :origin, 'pending')
ON CONFLICT (sandbox_id, transaction_id) DO NOTHING
RETURNING id;                       -- no row → COMMIT, return stored result, stop

-- 2. lock and check the ghost
SELECT * FROM ghosts WHERE sandbox_id = :sbx AND ghost_id = :ghost FOR UPDATE;
--    status <> 'pending'          → result 'conflict', HTTP 409
--    expires_at <= now()          → set status 'expired', result 'expired', HTTP 409

-- 3a. revision or cancellation: optimistic version bump
UPDATE decisions
SET current_version = current_version + 1,
    status = CASE WHEN :kind = 'cancellation' THEN 'withdrawn'::lineage_status_t ELSE status END,
    updated_at = now()
WHERE sandbox_id = :sbx AND decision_id = :target
  AND current_version = :base_version
  AND status = 'active'
RETURNING current_version;          -- zero rows → ghost.status = 'target_moved', HTTP 409

INSERT INTO decision_versions (sandbox_id, decision_id, version, kind, text, confidence, author_id, source_message_id, source_quote, ghost_id)
VALUES (:sbx, :target, :new_version, CASE WHEN :kind = 'cancellation' THEN 'withdrawn' ELSE 'revised' END, ...);

-- 3b. new_decision
UPDATE sandboxes SET decision_seq = decision_seq + 1 WHERE sandbox_id = :sbx RETURNING decision_seq;   -- → 'D-' || lpad(seq::text, 3, '0')
INSERT INTO decisions (...) ; INSERT INTO decision_versions (... version 1, kind 'created') ;

-- 4. resolve this ghost and the losers
UPDATE ghosts SET status = 'approved', resolved_at = now(), resolved_by = :actor WHERE ghost_id = :ghost;
UPDATE ghosts SET status = 'lost_to_competing', resolved_at = now(), resolved_by = 'system'
WHERE sandbox_id = :sbx AND target_decision_id = :target AND status = 'pending' AND ghost_id <> :ghost
RETURNING ghost_id;

-- 5. outbox rows, one per event, seq from next_event_seq(:sbx), caused_by_visitor = (origin = 'external' AND source = 'sim'),
--    plus decision_evidence (status 'gathering') for the new version
-- 6. UPDATE review_actions SET result = 'applied'; UPDATE messages SET ... ;

COMMIT;
```

After commit, and only then:
1. the outbox publisher appends each unpublished `event_log` row to `sbx:{sandbox_id}:events` in `seq` order and sets `stream_id`, `published_at`
2. Celery task `retain_version` calls the memory layer, then `watch_evidence` polls for consolidation
3. the Slack handler (if the action came from Slack) replaces the review message with the outcome

Steps 1 to 3 are crash-safe: if the process dies after commit, the sweeper republishes unpublished rows and a startup task re-enqueues `retain_version` for any `decision_evidence` row with no `hindsight_memory_id`.

## 4. Reject

```sql
SELECT ... FROM ghosts WHERE ... FOR UPDATE;       -- must be pending, else 409
UPDATE ghosts SET status = 'rejected', resolved_at = now(), resolved_by = :actor WHERE ...;
INSERT INTO event_log ... 'ghost.rejected' reason 'rejected';
-- if the target's pending group shrinks to one, also emit ghost.competing with an empty list
```

Reject uses the same idempotency insert on `review_actions`.

## 5. Expiry sweep

Every `review.expire_sweep_seconds`:

```sql
UPDATE ghosts SET status = 'expired', resolved_at = now(), resolved_by = 'system'
WHERE status = 'pending' AND expires_at <= now()
RETURNING sandbox_id, ghost_id, target_decision_id;
```

For each row: write `ghost.expired` (reason `expired_never_reviewed`) to the outbox, and apply the competing-group shrink rule. Unreviewed ghosts never change the graph.

## 6. Version counters

| Counter | Where | Meaning | Rule |
|---|---|---|---|
| `decisions.current_version` | per decision | version of the lineage | incremented only inside approve, guarded by `current_version = :base_version` |
| `sandboxes.event_counter` / `event_log.seq` | per sandbox | total order of events | incremented only through `next_event_seq`; clients drop any event with `seq` less than or equal to the last they applied |

`events.schema.json` exposes `seq` as `version_counter`.

## 7. Loop and duplicate rules

- Every inbound write carries `origin` and `transaction_id`. `origin = system` is dropped at ingest.
- Slack: `transaction_id = uuid5(NAMESPACE, "{team_id}:{event_id}")`, so redelivery of the same Slack event is a duplicate. See `slack-contract.md`.
- Review actions are idempotent on `transaction_id`. A second click on the same button returns the first result.
- Bot posts carry Slack message metadata `origin=system` and are also filtered by bot user ID. Two independent checks.

## 8. Sandbox lifecycle

```
provisioning ─(Postgres rows copied + Hindsight clone succeeded)→ ready
ready ─(now > expires_at)→ expiring ─(bank deleted, rows removed)→ deleted
ready ─(any message, review or SSE heartbeat with activity)→ ready, expires_at = now + idle_ttl_seconds
```

Provisioning copies the seed sandbox's `people`, `decisions`, `decision_versions`, `decision_people`, `decision_edges`, `decision_evidence` and `decision_seq` with the new `sandbox_id` in a single transaction, and calls `clone_bank` in parallel. If either fails, the sandbox is marked `deleted`, the partial bank is removed, and the visitor sees "demo is resting".

## 9. Evidence lifecycle

`decision_evidence` row created `gathering` at approval. `watch_evidence` polls every `consolidation.poll_interval_seconds` up to `give_up_seconds`. On success: `status = ready`, quotes and history stored, `reconciled` computed, event `evidence.ready` (with `version`). On failure: `unavailable`, event `evidence.unavailable`, no retry loop. Seed versions are inserted `ready` with quotes taken from `source_quote`.

## 10. What the UI may assume

- A `decision.*` event is a committed fact. The client applies it and never rolls it back.
- A `ghost.*` event is advisory and may be followed by `ghost.rejected` for any reason.
- Events within a sandbox arrive in `seq` order. After a reconnect, `Last-Event-ID` replays the missing ones, or the client refetches `/graph` if the stream no longer holds them (`last_event_id` in the snapshot says where to resume).
