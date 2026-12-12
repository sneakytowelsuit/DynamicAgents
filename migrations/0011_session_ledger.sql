-- 0011_session_ledger.sql: the durable session ledger (docs/mcp-compliance.md). Which skills a
-- hollow session loaded and the tool patterns each unlocked, so the MCP gateway can authorize a
-- call without a warm harness session (cold sessions, a gateway in its own process).
-- Keyed by the hollow session id; `owner` is the owning principal's subject, checked against the
-- capability token's `sub`. Forward-only.

CREATE TABLE session_ledger (
    session_id text             NOT NULL,
    skill      text             NOT NULL,
    owner      text             NOT NULL,
    patterns   jsonb            NOT NULL,   -- the skill's allowed-tools (a JSON array of strings)
    digest     text,                        -- SkillManifest.digest at load time
    loaded_at  double precision NOT NULL,
    PRIMARY KEY (session_id, skill)
);
