-- 0012_mcp_tasks.sql: durable MCP tasks (SEP-2663 tasks extension, SEP-2848 out-of-band
-- approval). A task holds one gated tool call (or a pending load_skill) until its approvals are
-- decided. The row is the call binding: tool, FULL arguments, originating session + owner.
-- `claim_token` is the execution claim: set once, compare-and-set, so a task runs at most once.
-- Forward-only.

CREATE TABLE mcp_tasks (
    task_id          text PRIMARY KEY,
    session_id       text             NOT NULL,
    owner            text             NOT NULL,           -- Principal.subject (task access)
    kind             text             NOT NULL CHECK (kind IN ('tool', 'load')),
    name             text             NOT NULL,           -- full tool name, or skill name
    server           text,
    tool             text,
    args             jsonb            NOT NULL,           -- the full arguments (server-side only)
    approval_ids     jsonb            NOT NULL,           -- JSON array of approval ids
    request_id       text             NOT NULL,
    status           text             NOT NULL
        CHECK (status IN ('working', 'input_required', 'completed', 'cancelled', 'failed')),
    status_message   text,
    created_at       double precision NOT NULL,
    updated_at       double precision NOT NULL,
    ttl_ms           bigint,
    poll_interval_ms integer          NOT NULL,
    claim_token      text,
    claimed_at       double precision,
    result           jsonb,
    error            jsonb,
    disposition      text
);

CREATE INDEX mcp_tasks_open_idx ON mcp_tasks (created_at) WHERE status IN ('working', 'input_required');
CREATE INDEX mcp_tasks_session_idx ON mcp_tasks (session_id);
