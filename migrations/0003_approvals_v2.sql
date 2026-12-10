-- 0003_approvals_v2.sql: approvals v2 (docs/approvals-v2.md): decision deadline vs grant expiry,
-- scheduled grants, re-request chains, private summaries, standing approvals, snooze reminders,
-- delayed outbox delivery. Forward-only; existing rows keep working (all new columns nullable
-- or defaulted; shared defaults true so pre-v2 approvals stay visible to approvers).

ALTER TABLE approvals
    ADD COLUMN decision_deadline double precision,   -- REQUESTED past this -> EXPIRED
    ADD COLUMN effective_at      double precision,   -- GRANTED but inactive before this
    ADD COLUMN supersedes        text,               -- re-request chain: the approval it follows
    ADD COLUMN justification     text,
    ADD COLUMN via_standing      text,
    ADD COLUMN summary           text,               -- what approvers see INSTEAD of the prompt
    ADD COLUMN summary_source    text CHECK (summary_source IN ('model', 'requester', 'template')),
    ADD COLUMN shared            boolean NOT NULL DEFAULT true,
    ADD COLUMN deadline_extended_by text;
CREATE INDEX approvals_supersedes_idx ON approvals (supersedes) WHERE supersedes IS NOT NULL;

-- Per-approver snooze ("decide later"). One row per (approval, approver); delivered once.
CREATE TABLE approval_reminders (
    approval_id text NOT NULL,
    approver    text NOT NULL,
    remind_at   double precision NOT NULL,
    PRIMARY KEY (approval_id, approver)
);
CREATE INDEX approval_reminders_due_idx ON approval_reminders (remind_at);

CREATE TABLE standing_approvals (
    ord        bigserial UNIQUE,
    id         text PRIMARY KEY,
    requester  text NOT NULL,                  -- Principal.subject
    gate       text NOT NULL,
    skill      text,                           -- NULL = any skill requiring the gate
    created_by text NOT NULL,
    starts_at  double precision NOT NULL,
    ends_at    double precision NOT NULL,
    note       text,
    revoked_at double precision,
    revoked_by text
);
CREATE INDEX standing_match_idx ON standing_approvals (requester, gate);

-- Outbox: a message is claimable only once not_before has passed (scheduled resume).
-- visible_at already gates claim(), so not_before is stored there; the column keeps the intent.
ALTER TABLE outbox ADD COLUMN not_before double precision;
