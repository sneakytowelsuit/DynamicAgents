---
name: ticket-desk
description: Look up and create support tickets in the ticket desk. Use when the user asks to see their tickets, file or open a ticket, report an issue to the desk, or asks who the ticket system thinks they are.
allowed-tools: mcp__tickets__whoami mcp__tickets__list_my_tickets mcp__tickets__create_ticket
metadata:
  hollow-requires: "ticket_writer"
  hollow-on-deny: "deny"
  hollow-mcp: "tickets"
  hollow-triggers: "\\b(my tickets?|(create|open|file|raise|log)\\s+(a\\s+)?ticket|ticket\\s+desk|tickets?\\s+system)\\b"
---

# Ticket desk

Tools come from the `tickets` MCP server; the server sees who is asking, and who acted for them.

- `mcp__tickets__whoami`: show the identity the ticket server sees (sub, azp, act). Use it when the
  user asks "who am I to the ticket system", or to explain an attribution.
- `mcp__tickets__list_my_tickets`: the user's own tickets only.
- `mcp__tickets__create_ticket(title, body)`: file a ticket for the user. Use a short imperative
  title and put the details in the body. Confirm the title with the user if it is ambiguous.

Every result has an `attribution` block; quote `created_by` and `created_via` when asked who
filed a ticket. Closing old tickets is a different skill (`ticket-admin`).
