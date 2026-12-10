-- 0006_skill_versions.sql: wave 4 (docs/wave4.md section 2). Remote (SEP-2640) skill versions:
-- a content-addressed bundle cache plus each version's review state, so a held update never
-- takes the last approved version offline ("stale-while-review"). Forward-only.

CREATE TABLE skill_bundles (
    source     text NOT NULL,
    skill      text NOT NULL,
    digest     text NOT NULL,               -- compute_digest over the files
    files      jsonb NOT NULL,              -- {relative path: base64 bytes}
    created_at double precision NOT NULL,
    PRIMARY KEY (source, skill, digest)
);

CREATE TABLE skill_versions (
    source       text NOT NULL,
    skill        text NOT NULL,
    digest       text NOT NULL,
    fingerprint  jsonb NOT NULL,
    state        text NOT NULL CHECK (state IN ('approved', 'held', 'rejected')),
    fetched_at   double precision NOT NULL,  -- last time the source offered this version
    approval_id  text,                       -- the kind='skill_update' approval of a held version
    decided_by   text,
    PRIMARY KEY (source, skill, digest)
);
CREATE INDEX skill_versions_state_idx ON skill_versions (source, skill, state, fetched_at);
