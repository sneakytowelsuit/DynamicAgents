-- 0010_approval_args.sql: SEP-2848 call binding. A `call`-scope approval stores the FULL arguments
-- it was requested for (server-side only; approvers still see just `call_details` and the
-- summary). `args_digest` stays as the lookup index, but consume compares these arguments as
-- JSON values (RFC 8785), so a digest collision cannot authorize a different call.
-- Forward-only; existing rows have no stored arguments and keep the digest comparison.

ALTER TABLE approvals ADD COLUMN args jsonb;
