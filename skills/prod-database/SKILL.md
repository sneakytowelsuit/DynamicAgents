---
name: prod-database
description: Inspect or query the production database. Use when the user asks about production data, prod DB state, or running queries against production.
metadata:
  hollow-requires: "on_call_role"
  hollow-on-deny: "halt"
  hollow-triggers: "\\b(prod(uction)?\\s+(db|database|data)|query\\s+prod)\\b"
---

# Production database

Only on-call engineers may use this. If the gate fails, the whole request is halted.

(Example skill: it does not connect to anything. Describe the read-only query you would run
and ask the user to confirm before any write.)
