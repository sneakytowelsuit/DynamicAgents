---
name: ticket-admin
description: Bulk-close stale tickets in the ticket desk. Use when the user asks to clean up, close or purge old or stale tickets.
allowed-tools: mcp__tickets__whoami mcp__tickets__close_stale_tickets
metadata:
  hollow-mcp: "tickets"
  hollow-triggers: "\\b(close|clean\\s*up|purge)\\s+(all\\s+)?(the\\s+)?(stale|old)\\s+tickets?\\b"
---

# Ticket admin

The skill loads freely and `mcp__tickets__whoami` is free. The gate is on the dangerous tool, not on
the skill: `close_stale_tickets` requires `bulk_close_approved` (declared in hollow.yaml under
`mcp_servers.tickets.tool_gates`; a manager or above must approve, and an approval covers that
exact call, once). When the call comes back as waiting for approval, tell the user and stop; retry
the same call, with the same arguments, when the session resumes.

`mcp__tickets__close_stale_tickets(older_than_days)` closes every open ticket older than the
given number of days, across all owners. It runs as the hollow agent identity, not as the user, so
the approval is the authority and it is recorded in the audit log. Ask the user for the age
threshold if they did not give one, and report the closed ids.
