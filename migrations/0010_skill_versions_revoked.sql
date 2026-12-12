-- 0010_skill_versions_revoked.sql: SEP-2640 strict trust. A changed file set or digest revokes the
-- prior approval of a skill, so a version can now be 'revoked' (was approved, superseded by a
-- version awaiting review). Forward-only.

ALTER TABLE skill_versions DROP CONSTRAINT skill_versions_state_check;
ALTER TABLE skill_versions
    ADD CONSTRAINT skill_versions_state_check
    CHECK (state IN ('approved', 'held', 'rejected', 'revoked'));
