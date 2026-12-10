-- 0002_audit.sql: gateway audit log (hollow.core.types.AuditLog). Append-only; arguments are
-- never stored, only args_digest.
CREATE TABLE audit (
    ord           bigserial UNIQUE,            -- insertion order, tie-break for equal ts
    id            text PRIMARY KEY,
    ts            double precision NOT NULL,   -- epoch seconds
    session_id    text NOT NULL,
    request_id    text NOT NULL,
    server        text NOT NULL,
    tool          text NOT NULL,
    skill         text,
    requester     text NOT NULL,
    acting_as     text,
    actor         text,
    identity_mode text,
    approval_ids  jsonb NOT NULL DEFAULT '[]',
    approvers     jsonb NOT NULL DEFAULT '[]',
    token_jti     text,
    outcome       text NOT NULL CHECK (outcome IN ('allowed', 'denied', 'error')),
    problem       jsonb,
    args_digest   text,
    duration_ms   double precision
);
CREATE INDEX audit_session_idx   ON audit (session_id, ts);
CREATE INDEX audit_requester_idx ON audit (requester, ts);
CREATE INDEX audit_ts_idx        ON audit (ts);
