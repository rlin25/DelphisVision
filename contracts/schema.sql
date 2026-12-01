-- Delphi's Vision (mini): PostgreSQL schema. PostgreSQL 15+.
-- One database, shared tables, every row carries sandbox_id.
-- Row-level security and per-tenant partitions are roadmap, not built.
--
-- Graph model: a "decision" is a lineage. Each revision adds a row to
-- decision_versions. The graph UI draws one node per version, chained left to
-- right by time, plus cross-lineage edges from decision_edges. A ghost is a
-- proposed next version that is not yet in decision_versions.

CREATE TYPE team_t            AS ENUM ('product', 'engineering', 'marketing', 'finance');
CREATE TYPE lineage_status_t  AS ENUM ('active', 'superseded', 'withdrawn');
CREATE TYPE version_kind_t    AS ENUM ('created', 'revised', 'withdrawn');
CREATE TYPE ghost_kind_t      AS ENUM ('new_decision', 'revision', 'cancellation');
CREATE TYPE ghost_status_t    AS ENUM ('pending', 'approved', 'rejected', 'expired', 'lost_to_competing', 'target_moved');
CREATE TYPE message_status_t  AS ENUM ('queued', 'processing', 'processed', 'failed', 'dropped');
CREATE TYPE origin_t          AS ENUM ('external', 'system');
CREATE TYPE source_t          AS ENUM ('slack', 'sim', 'seed', 'synthetic');
CREATE TYPE sandbox_kind_t    AS ENUM ('seed', 'visitor', 'slack', 'synthetic');
CREATE TYPE sandbox_state_t   AS ENUM ('provisioning', 'ready', 'expiring', 'deleted');
CREATE TYPE evidence_status_t AS ENUM ('gathering', 'ready', 'unavailable');
CREATE TYPE edge_kind_t       AS ENUM ('supersedes', 'relates');

-- ---------------------------------------------------------------------------
-- Sandboxes and sessions
-- ---------------------------------------------------------------------------

CREATE TABLE sandboxes (
    sandbox_id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind             sandbox_kind_t  NOT NULL,
    state            sandbox_state_t NOT NULL DEFAULT 'provisioning',
    bank_id          text NOT NULL UNIQUE,            -- Hindsight bank, never client supplied
    event_counter    bigint NOT NULL DEFAULT 0,       -- monotonic per sandbox; becomes event_log.seq
    decision_seq     integer NOT NULL DEFAULT 0,      -- last issued D-nnn number
    created_at       timestamptz NOT NULL DEFAULT now(),
    last_active_at   timestamptz NOT NULL DEFAULT now(),
    expires_at       timestamptz,                     -- null for seed, slack, synthetic
    CHECK (kind IN ('seed', 'slack', 'synthetic') OR expires_at IS NOT NULL)
);
CREATE INDEX sandboxes_expiry_idx ON sandboxes (expires_at) WHERE state = 'ready' AND expires_at IS NOT NULL;

CREATE TABLE sessions (
    session_id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    sandbox_id       uuid NOT NULL UNIQUE REFERENCES sandboxes ON DELETE CASCADE,
    ip_hash          text NOT NULL,                   -- salted hash, never the raw IP
    created_at       timestamptz NOT NULL DEFAULT now(),
    last_seen_at     timestamptz NOT NULL DEFAULT now(),
    spent_usd        numeric(10, 6) NOT NULL DEFAULT 0,
    messages_counted integer NOT NULL DEFAULT 0
);
CREATE INDEX sessions_ip_idx ON sessions (ip_hash, created_at);

-- ---------------------------------------------------------------------------
-- People
-- ---------------------------------------------------------------------------

CREATE TABLE people (
    sandbox_id  uuid NOT NULL REFERENCES sandboxes ON DELETE CASCADE,
    person_id   text NOT NULL,
    name        text NOT NULL,
    role        text NOT NULL,
    team        team_t,
    PRIMARY KEY (sandbox_id, person_id)
);

-- ---------------------------------------------------------------------------
-- Decisions (lineages) and versions (graph nodes)
-- ---------------------------------------------------------------------------

CREATE TABLE decisions (
    sandbox_id       uuid NOT NULL REFERENCES sandboxes ON DELETE CASCADE,
    decision_id      text NOT NULL CHECK (decision_id ~ '^D-[0-9]{3,}$'),
    title            text NOT NULL CHECK (char_length(title) BETWEEN 1 AND 80),
    team             team_t NOT NULL,
    owner_id         text,
    status           lineage_status_t NOT NULL DEFAULT 'active',
    current_version  integer NOT NULL DEFAULT 1 CHECK (current_version >= 1),  -- monotonic, optimistic lock
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sandbox_id, decision_id),
    FOREIGN KEY (sandbox_id, owner_id) REFERENCES people (sandbox_id, person_id)
);
CREATE INDEX decisions_active_idx ON decisions (sandbox_id) WHERE status = 'active';

CREATE TABLE decision_versions (
    sandbox_id         uuid NOT NULL,
    decision_id        text NOT NULL,
    version            integer NOT NULL CHECK (version >= 1),
    kind               version_kind_t NOT NULL,
    text               text NOT NULL CHECK (char_length(text) BETWEEN 1 AND 400),
    confidence         real CHECK (confidence BETWEEN 0 AND 1),       -- null for seed history
    author_id          text,
    source_message_id  uuid,                                           -- messages.message_id, null for seed
    source_quote       text,                                           -- original wording, shown in the evidence panel
    ghost_id           text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sandbox_id, decision_id, version),
    FOREIGN KEY (sandbox_id, decision_id) REFERENCES decisions ON DELETE CASCADE,
    CHECK ((version = 1) = (kind = 'created'))
);

CREATE TABLE decision_people (
    sandbox_id   uuid NOT NULL,
    decision_id  text NOT NULL,
    person_id    text NOT NULL,
    involvement  text NOT NULL CHECK (involvement IN ('owner', 'author', 'stakeholder')),
    PRIMARY KEY (sandbox_id, decision_id, person_id),
    FOREIGN KEY (sandbox_id, decision_id) REFERENCES decisions ON DELETE CASCADE,
    FOREIGN KEY (sandbox_id, person_id)   REFERENCES people    ON DELETE CASCADE
);

-- Cross-lineage edges only. Version chains inside one lineage are implied by (decision_id, version).
CREATE TABLE decision_edges (
    sandbox_id    uuid NOT NULL,
    from_decision text NOT NULL,       -- for 'supersedes': the newer decision
    to_decision   text NOT NULL,       -- for 'supersedes': the older decision it replaced
    kind          edge_kind_t NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sandbox_id, from_decision, to_decision, kind),
    FOREIGN KEY (sandbox_id, from_decision) REFERENCES decisions ON DELETE CASCADE,
    FOREIGN KEY (sandbox_id, to_decision)   REFERENCES decisions ON DELETE CASCADE,
    CHECK (from_decision <> to_decision)
);

-- ---------------------------------------------------------------------------
-- Messages (ingest) and ghosts (review queue)
-- ---------------------------------------------------------------------------

CREATE TABLE messages (
    message_id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    sandbox_id          uuid NOT NULL REFERENCES sandboxes ON DELETE CASCADE,
    source              source_t NOT NULL,
    channel_id          text,
    author_id           text NOT NULL,
    text                text NOT NULL CHECK (char_length(text) BETWEEN 1 AND 2000),  -- config.classifier.max_message_chars governs, this is a backstop
    origin              origin_t NOT NULL,
    transaction_id      uuid NOT NULL,
    slack_ts            text,
    status              message_status_t NOT NULL DEFAULT 'queued',
    label               text,
    target_decision_id  text,
    confidence          real CHECK (confidence BETWEEN 0 AND 1),
    counted_in_meter    boolean NOT NULL DEFAULT false,
    error               text,
    created_at          timestamptz NOT NULL DEFAULT now(),
    processed_at        timestamptz,
    UNIQUE (sandbox_id, transaction_id)
);
CREATE UNIQUE INDEX messages_slack_ts_idx ON messages (sandbox_id, slack_ts) WHERE slack_ts IS NOT NULL;
CREATE INDEX messages_recent_idx ON messages (sandbox_id, created_at DESC);

CREATE TABLE ghosts (
    ghost_id            text PRIMARY KEY,                                  -- 'gh_' + 12 url-safe chars
    sandbox_id          uuid NOT NULL REFERENCES sandboxes ON DELETE CASCADE,
    kind                ghost_kind_t NOT NULL,
    target_decision_id  text,
    base_version        integer,                                           -- target's current_version when proposed
    message_id          uuid NOT NULL REFERENCES messages,
    proposed_text       text NOT NULL CHECK (char_length(proposed_text) BETWEEN 1 AND 400),
    proposed_title      text CHECK (char_length(proposed_title) <= 80),    -- new_decision only
    proposed_team       team_t,                                            -- new_decision only
    confidence          real NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    adversary_challenge text CHECK (char_length(adversary_challenge) <= 280),
    candidate_source    text CHECK (candidate_source IN ('recall', 'all_active')),   -- how the classifier's candidates were found (shown in the UI as Hindsight's match)
    candidate_matches   jsonb,                                                       -- [{decision_id, rank, current_version}] top candidates as given to the classifier
    status              ghost_status_t NOT NULL DEFAULT 'pending',
    created_at          timestamptz NOT NULL DEFAULT now(),
    expires_at          timestamptz NOT NULL,
    resolved_at         timestamptz,
    resolved_by         text,
    slack_channel       text,                                              -- where the review prompt was posted (Slack sandbox only)
    slack_prompt_ts     text,                                              -- ts of that prompt, so it can be updated or replaced
    FOREIGN KEY (sandbox_id, target_decision_id) REFERENCES decisions,
    CHECK (
        (kind = 'new_decision' AND target_decision_id IS NULL AND base_version IS NULL AND proposed_title IS NOT NULL)
        OR
        (kind <> 'new_decision' AND target_decision_id IS NOT NULL AND base_version IS NOT NULL)
    ),
    CHECK ((status = 'pending') = (resolved_at IS NULL))
);
CREATE INDEX ghosts_pending_expiry_idx ON ghosts (expires_at) WHERE status = 'pending';
CREATE INDEX ghosts_pending_target_idx ON ghosts (sandbox_id, target_decision_id) WHERE status = 'pending';

CREATE TABLE review_actions (
    id              bigserial PRIMARY KEY,
    sandbox_id      uuid NOT NULL REFERENCES sandboxes ON DELETE CASCADE,
    ghost_id        text NOT NULL REFERENCES ghosts,
    transaction_id  uuid NOT NULL,
    action          text NOT NULL CHECK (action IN ('approve', 'reject')),
    actor_id        text NOT NULL,
    origin          origin_t NOT NULL,
    result          text NOT NULL,                  -- 'applied', 'conflict', 'expired', 'duplicate'
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (sandbox_id, transaction_id)
);

-- ---------------------------------------------------------------------------
-- Evidence cache (filled from Hindsight after consolidation)
-- ---------------------------------------------------------------------------

CREATE TABLE decision_evidence (
    sandbox_id          uuid NOT NULL,
    decision_id         text NOT NULL,
    version             integer NOT NULL,
    status              evidence_status_t NOT NULL DEFAULT 'gathering',
    quotes              jsonb NOT NULL DEFAULT '[]',          -- [{"text": "...", "source_message_id": "..."}]
    history             jsonb NOT NULL DEFAULT '[]',          -- earlier belief states, oldest first
    observation         text,                                 -- Hindsight's current belief (consolidated observation text) when ready
    hindsight_memory_id text,
    operation_id        text,
    reconciled          boolean,
    attempts            integer NOT NULL DEFAULT 0,
    updated_at          timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sandbox_id, decision_id, version),
    FOREIGN KEY (sandbox_id, decision_id, version) REFERENCES decision_versions ON DELETE CASCADE
);
CREATE INDEX decision_evidence_gathering_idx ON decision_evidence (updated_at) WHERE status = 'gathering';

-- ---------------------------------------------------------------------------
-- Event log (outbox). Written in the same transaction as the change it describes.
-- A publisher appends unpublished rows to the Redis stream sbx:{sandbox_id}:events.
-- ---------------------------------------------------------------------------

CREATE TABLE event_log (
    sandbox_id         uuid NOT NULL REFERENCES sandboxes ON DELETE CASCADE,
    seq                bigint NOT NULL,                        -- from next_event_seq(), monotonic per sandbox
    type               text NOT NULL,
    transaction_id     uuid NOT NULL,
    origin             origin_t NOT NULL,
    caused_by_visitor  boolean NOT NULL DEFAULT false,
    payload            jsonb NOT NULL,
    ts                 timestamptz NOT NULL DEFAULT now(),
    stream_id          text,                                   -- Redis entry ID once published
    published_at       timestamptz,
    PRIMARY KEY (sandbox_id, seq)
);
CREATE INDEX event_log_unpublished_idx ON event_log (ts) WHERE published_at IS NULL;

CREATE FUNCTION next_event_seq(p_sandbox uuid) RETURNS bigint
LANGUAGE sql AS $$
    UPDATE sandboxes SET event_counter = event_counter + 1
    WHERE sandbox_id = p_sandbox
    RETURNING event_counter;
$$;

-- ---------------------------------------------------------------------------
-- Usage ledger (every model call and Hindsight spend) and dead letters
-- ---------------------------------------------------------------------------

CREATE TABLE usage_ledger (
    id           bigserial PRIMARY KEY,
    sandbox_id   uuid REFERENCES sandboxes ON DELETE SET NULL,
    session_id   uuid REFERENCES sessions ON DELETE SET NULL,
    message_id   uuid REFERENCES messages ON DELETE SET NULL,
    kind         text NOT NULL CHECK (kind IN ('classify', 'adversary', 'hindsight_retain', 'hindsight_consolidate', 'synthetic')),
    tokens_in    integer NOT NULL DEFAULT 0,
    tokens_out   integer NOT NULL DEFAULT 0,
    cost_usd     numeric(10, 6) NOT NULL DEFAULT 0,
    counted      boolean NOT NULL DEFAULT true,               -- false for failed attempts and synthetic checks
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX usage_ledger_day_idx ON usage_ledger (created_at) WHERE counted;

CREATE VIEW daily_spend AS
SELECT date_trunc('day', created_at AT TIME ZONE 'UTC') AS day_utc,
       sum(cost_usd) AS spent_usd
FROM usage_ledger
WHERE counted
GROUP BY 1;

CREATE TABLE dead_letters (
    id           bigserial PRIMARY KEY,
    sandbox_id   uuid REFERENCES sandboxes ON DELETE SET NULL,
    message_id   uuid REFERENCES messages ON DELETE SET NULL,
    task         text NOT NULL,
    error        text NOT NULL,
    payload      jsonb,
    attempts     integer NOT NULL DEFAULT 1,
    created_at   timestamptz NOT NULL DEFAULT now(),
    resolved_at  timestamptz
);
CREATE INDEX dead_letters_open_idx ON dead_letters (created_at) WHERE resolved_at IS NULL;
