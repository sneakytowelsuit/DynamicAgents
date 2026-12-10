---
name: ticket-admin
description: Bulk-close stale tickets in the ticket desk. Use when the user asks to clean up, close or purge old or stale tickets.
allowed-tools: mcp__tickets__whoami mcp__tickets__close_stale_tickets
metadata:
  hollow-requires: "bulk_close_approved"
  hollow-on-deny: "ask"
  hollow-mcp: "tickets"
  hollow-triggers: "\\b(close|clean\\s*up|purge)\\s+(all\\s+)?(the\\s+)?(stale|old)\\s+tickets?\\b"
---

# Ticket admin

Gate: `bulk_close_approved` (a manager or above must approve; unavailable until granted).

`mcp__tickets__close_stale_tickets(older_than_days)` closes every open ticket older than the
given number of days, across all owners. It runs as the hollow agent identity, not as the user, so
the approval is the authority and it is recorded in the audit log. Ask the user for the age
threshold if they did not give one, and report the closed ids.
