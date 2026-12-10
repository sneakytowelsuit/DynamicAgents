-- 0007_audit_pending.sql: wave 4. A tool call held by a tool-stage approval gate is audited as
-- 'pending' (it used to be recorded as 'denied' with an approval-required problem).
ALTER TABLE audit DROP CONSTRAINT IF EXISTS audit_outcome_check;
ALTER TABLE audit ADD CONSTRAINT audit_outcome_check
    CHECK (outcome IN ('allowed', 'denied', 'pending', 'error'));
