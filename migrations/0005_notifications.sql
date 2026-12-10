-- 0005_notifications.sql: wave 4 (docs/wave4.md section 1). Durable, per-recipient notifications
-- (reminders, "session X needs you", skill-update reviews). `dedupe_key` is UNIQUE so delivering
-- the same thing twice changes nothing. Inserts also pg_notify('hollow_notifications', id).
-- Forward-only.

CREATE TABLE notifications (
    ord         bigserial UNIQUE,
    id          text PRIMARY KEY,
    recipient   text NOT NULL,                 -- Principal.subject
    type        text NOT NULL CHECK (type IN ('reminder', 'waiting_for_user', 'skill_update')),
    data        jsonb NOT NULL DEFAULT '{}'::jsonb,   -- never raw prompts or tool args
    created_at  double precision NOT NULL,
    dedupe_key  text UNIQUE,
    read_at     double precision,
    resolved_at double precision,
    session_id  text,
    approval_id text
);
CREATE INDEX notifications_recipient_idx ON notifications (recipient, ord);
CREATE INDEX notifications_approval_idx ON notifications (approval_id) WHERE approval_id IS NOT NULL;
CREATE INDEX notifications_session_idx ON notifications (session_id) WHERE session_id IS NOT NULL;
