-- 0004_approvals_tools.sql: wave 4 (docs/wave4.md). Tool-stage approvals (tool + args binding,
-- single-use "call" grants) and operator reviews of held remote skill versions (kind).
-- Forward-only; existing rows are kind 'gate' with no tool.

ALTER TABLE approvals
    ADD COLUMN kind        text NOT NULL DEFAULT 'gate' CHECK (kind IN ('gate', 'skill_update')),
    ADD COLUMN tool        text,               -- TOOL-stage approvals: tool full name
    ADD COLUMN args_digest text,               -- scope "call": bound to these exact args
    ADD COLUMN consumed_at double precision;   -- scope "call": a used grant no longer counts

-- One open request per (session, skill, gate, tool, args): widen the idempotency key.
DROP INDEX approvals_one_open_idx;
CREATE UNIQUE INDEX approvals_one_open_idx
    ON approvals (session_id, (coalesce(skill, '')), gate, (coalesce(tool, '')),
                  (coalesce(args_digest, '')))
    WHERE state = 'requested';
