-- 0001_init.sql: the durable state behind the interfaces in hollow/core/types.py.
-- Applied once by hollow.store.migrate (hollow-migrate); never edit after release, add 0002_...

-- SessionStore ---------------------------------------------------------------------------
CREATE TABLE sessions (
    id            text PRIMARY KEY,            -- the PLATFORM's session id, canonical
    owner         jsonb NOT NULL,              -- Principal snapshot
    owner_subject text NOT NULL,               -- denormalised owner->>'subject' for list_for_owner
    title         text NOT NULL,
    created_at    double precision NOT NULL,   -- epoch seconds (matches SessionRecord.created_at)
    policy        jsonb NOT NULL,              -- Policy snapshot
    harness       jsonb NOT NULL DEFAULT '{}'  -- e.g. {"claude_sdk_session": "..."}
);
CREATE INDEX sessions_owner_idx ON sessions (owner_subject, created_at);

-- Idempotency ledger for SessionStore.claim_request: PK conflict == "seen before".
CREATE TABLE session_requests (
    session_id text NOT NULL,
    request_id text NOT NULL,
    claimed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, request_id)
);

-- EventLog -------------------------------------------------------------------------------
-- One counter row per session. Appends do UPDATE ... last_seq + 1 on it, which takes a row
-- lock: appenders for the same session serialise, so seq has no gaps and becomes visible
-- in order (the lock is held until the event row commits). Different sessions do not contend.
CREATE TABLE event_counters (
    session_id text PRIMARY KEY,
    last_seq   bigint NOT NULL
);
CREATE TABLE events (
    session_id text NOT NULL,
    seq        bigint NOT NULL,
    ts         double precision NOT NULL,
    type       text NOT NULL,
    request_id text NOT NULL,
    data       jsonb NOT NULL,
    PRIMARY KEY (session_id, seq)               -- the replay query is a range scan on this
);

-- ApprovalStore ----------------------------------------------------------------------------
CREATE TABLE approvals (
    ord          bigserial UNIQUE,              -- insertion order ("most recent" for find)
    id           text PRIMARY KEY,
    session_id   text NOT NULL,
    skill        text,
    gate         text NOT NULL,
    reason       text NOT NULL,
    requested_by text NOT NULL,
    approvers    jsonb NOT NULL,                -- ApproverPolicy snapshot
    state        text NOT NULL DEFAULT 'requested'
                 CHECK (state IN ('requested', 'granted', 'rejected', 'expired')),
    decided_by   text,
    note         text,
    skill_digest text,
    created_at   double precision NOT NULL,
    expires_at   double precision,
    decided_at   double precision
);
CREATE INDEX approvals_session_idx ON approvals (session_id, ord);
CREATE INDEX approvals_pending_idx ON approvals (ord) WHERE state = 'requested';
-- `request` is idempotent while an approval for (session, skill, gate) is still REQUESTED:
-- the partial unique index makes that a database guarantee, not a race. coalesce() because
-- NULL skills (global preconditions) must collide with each other too.
CREATE UNIQUE INDEX approvals_one_open_idx
    ON approvals (session_id, (coalesce(skill, '')), gate) WHERE state = 'requested';

-- TranscriptStore ----------------------------------------------------------------------------
CREATE TABLE transcript_entries (
    id         bigserial PRIMARY KEY,           -- append order
    session_id text NOT NULL,
    key        text NOT NULL,
    uuid       text,                            -- entry->>'uuid' when present, for dedupe
    entry      jsonb NOT NULL
);
CREATE INDEX transcript_load_idx ON transcript_entries (session_id, key, id);
CREATE UNIQUE INDEX transcript_dedupe_idx
    ON transcript_entries (session_id, key, uuid) WHERE uuid IS NOT NULL;

-- SessionLease -------------------------------------------------------------------------------
-- A row with holder + expiry (not advisory locks): see hollow/store/postgres.py for why.
CREATE TABLE session_leases (
    session_id text PRIMARY KEY,
    holder     text NOT NULL,
    expires_at timestamptz NOT NULL
);

-- Outbox -------------------------------------------------------------------------------------
CREATE TABLE outbox (
    id         text PRIMARY KEY,
    topic      text NOT NULL,
    key        text NOT NULL,
    payload    jsonb NOT NULL,
    dedupe_key text NOT NULL UNIQUE,
    attempts   integer NOT NULL DEFAULT 0,
    visible_at timestamptz NOT NULL DEFAULT now(),  -- claimable once <= now(); claim pushes it out
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    done_at    timestamptz,
    last_error text
);
CREATE INDEX outbox_ready_idx ON outbox (topic, visible_at, created_at) WHERE done_at IS NULL;
