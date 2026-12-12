-- 0009_approval_call_details.sql: operator-declared tool-call fields shown verbatim to approvers
-- (docs/approvals-v2.md section 4). Only fields the operator listed in `approver_fields` are
-- stored; undeclared arguments never reach this table. Forward-only; existing rows have none.

ALTER TABLE approvals ADD COLUMN call_details jsonb;
