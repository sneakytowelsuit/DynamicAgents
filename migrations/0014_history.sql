-- 0014_history.sql: the append-only event history that Dogwood policy gates replay
-- (docs/policy-dogwood.md). One row per fact hollow observed or decided: a tool request
-- (with the gate's verdict), its response or error, a skill load, a granted approval.
-- Written by hollow's enforcement points only; `ts` is the server clock, never a caller value;
-- `fields` holds only the operator-declared (history.record_fields) projections of the arguments.
-- Rows are never updated. Pruning (history.retention_s) deletes whole old rows. Forward-only.

CREATE TABLE history_events (
    ordinal    bigserial        PRIMARY KEY,
    ts         double precision NOT NULL,
    session_id text             NOT NULL,
    principal  text             NOT NULL,
    harness    text             NOT NULL,
    agent      text,
    gate       text,                         -- request rows are private to the gate that decided
    action     text             NOT NULL,    -- the full tool name (or a hollow action id)
    tool       text,                         -- bare tool name
    server     text,                         -- MCP server, NULL for built-ins
    kind       text             NOT NULL CHECK (kind IN ('request', 'response', 'error')),
    status     text             NOT NULL,
    call_key   text             NOT NULL DEFAULT '',
    fields     jsonb            NOT NULL DEFAULT '{}',
    tags       jsonb            NOT NULL DEFAULT '[]',
    dedupe_key text             UNIQUE
);
CREATE INDEX history_events_principal ON history_events (principal, ordinal);
CREATE INDEX history_events_session ON history_events (session_id, ordinal);
CREATE INDEX history_events_ts ON history_events (ts);
