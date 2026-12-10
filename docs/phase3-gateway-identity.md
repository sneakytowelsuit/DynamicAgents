# Phase 3: MCP gateway, identity modes, audit

These are the decisions agreed with the user on 2026-12-09, recorded in DESIGN.md under
"Phase 3 decisions". This file is the build spec. The contract types (`IdentityMode`,
`McpServerSpec`, `Credential`, `CredentialUnavailable`, `CredentialBroker`, `AuditRecord`,
`AuditLog`) are at the end of `src/hollow/core/types.py`.

## Shape

```
harness (Claude CLI, ...)  ──MCP/HTTP──▶  hollow gateway (in the runtime process)  ──MCP/HTTP + token──▶ downstream MCP
   tools: mcp__tickets__create_ticket       /mcp/<server>   per-session capability       tickets-mcp (validates Keycloak JWT)
          mcp__skills__release_notes__...   /mcp/skills     ledger re-check → broker → audit
```

* **Placement.** The gateway is an ASGI app mounted in the **runtime** (`hollow.host.http`), at
  `/mcp/<server>`. Turns run in the runtime, so the gateway shares the warm session state (the
  ledger, `user_token`, approvals) and needs no network hop. The harness reaches it over
  localhost HTTP. This keeps it harness-agnostic: anything that speaks MCP can use it.
* **Session binding.** For each turn the runtime issues a short-lived **capability token**: an
  HMAC over (session_id, request_id, expiry) using the runtime secret. The adapter puts it in
  each MCP server entry as `Authorization: Bearer …`. The gateway rejects calls with a missing,
  expired or other-session token, so one session can never use another session's tools or
  identity.
* **Names.** Each downstream server is registered with the harness under its **own name**,
  pointing at `/mcp/<name>`. Tool names therefore stay `mcp__<server>__<tool>`, and skill
  authors write exactly that in `allowed-tools`. The harness doesn't know a gateway exists.
* **Visibility.** `tools/list` for a server returns only the tools the session's ledger
  currently permits. When a skill loads, the ledger changes and the gateway sends
  `notifications/tools/list_changed`. Every call re-checks the ledger, because the list alone
  is not enforcement.
* **Skill scripts as typed tools.** A built-in `skills` server exposes the scripts of loaded
  skills that declare a schema: `scripts/<name>.py` plus `scripts/<name>.tool.json`, holding
  `{description, input_schema, argv?, stdin?}`. A skill may contain extra files, so this stays
  within the spec. The tool name is `mcp__skills__<skill>__<script>` (hyphens become
  underscores), and the script runs in the session workspace with a timeout. This replaces
  fragile `Bash(prefix:*)` patterns. The skill lists the tool in `allowed-tools`, and Bash is
  no longer needed.
* **Skill to server references.** `metadata: hollow-mcp: "tickets"` declares which servers a
  skill needs, so the adapter registers only those (plus `skills`) for the session.

## Identity modes (per server, overridable per tool, operator-controlled)

| Mode | Token sent downstream | How it is obtained | Without `user_token` (an approver resumed the session) |
|---|---|---|---|
| `user` | the user's identity: `sub` = user, `aud` = server | RFC 8693 token exchange at Keycloak. `subject_token` = the user's access token; the runtime is a confidential client allowed to exchange | `CredentialUnavailable(wait_for_user=True)`, so the session holds with "waiting for you to return" |
| `agent_for_user` | `sub` = user, `act.sub` = `hollow-agent` | Keycloak 26.8 delegation exchange (preview, **verify first**). Fallback: a client-credentials agent token plus a hollow-signed **actor attestation** JWT (`X-Hollow-Actor`: sub = user, act = agent, approvals) checked against the runtime's JWKS | allowed. The approval is the authority, recorded in the attestation and the audit log |
| `agent` | `hollow-agent` service account (client credentials) | client_credentials grant | allowed |
| `user_connected` | the user's third-party token | PKCE linking plus a vault (**deferred**) | — |

* The broker caches credentials per (session, server, mode) until shortly before expiry. It
  never logs tokens.
* A missing credential becomes a **problem** (RFC 9457). Proposed types: `credential-unavailable`,
  and `waiting-for-user` when `wait_for_user` is set. That problem is returned to the harness as
  the tool result error, and the session gets a `gate`-style event so the UI can show it.

## Audit

Every gateway call writes one `AuditRecord`, whether it was allowed, denied or errored. The
record links: tool → session → request → requester → the approvals (and approvers) that
enabled the skill → the identity mode → who the downstream saw (`acting_as` and `actor`) →
the token `jti` → a digest of the arguments → the outcome and problem. Implementations: memory,
and Postgres (migration `0002_audit.sql`). Read access: `GET /api/sessions/{id}/audit` for the
session owner, and `GET /api/audit` for admins (level `admin`).

## Demo: `tickets` MCP server

A small Python MCP server (streamable HTTP) that validates Keycloak JWTs: JWKS, issuer, and
`aud=tickets-mcp`. It records who did what:

| Tool | Identity mode | Behaviour |
|---|---|---|
| `whoami` | `user` | echoes the `sub`, `act` and `azp` the server saw |
| `list_my_tickets` | `user` | tickets where `owner == sub` |
| `create_ticket` | `agent_for_user` | `created_by = sub`, `created_via = act.sub`, plus any approval ids from the attestation |
| `close_stale_tickets` | `agent` | `closed_by = azp` (the agent) |

The demo skill `ticket-desk` uses these tools. Example gates: `create_ticket` requires level
`senior` or above, and `close_stale_tickets` is an ASK gate approved by `manager` and above.
The server's own records are compared with hollow's audit log in the end-to-end test.

## Keycloak changes (realm `hollow`)

* `hollow-agent`: a confidential client with a service account. This is the agent identity.
* `hollow-runtime`: a confidential client that performs token exchange; its secret is set by
  env in dev.
* `tickets-mcp`: a resource client (audience), with token-exchange permission from
  `hollow-runtime`.
* Delegation (`act`): enable the 26.8 preview feature if one exists (find the exact feature
  flag), and turn on user consent to `hollow-agent` acting for users (`may_act`). If it isn't
  workable, use the attestation fallback and say so.
* Both the Nix wrapper (`keycloak-dev`, with feature flags) and the compose `keycloak` service
  must get the same flags.

## Workstreams and ownership

| Workstream | Owns |
|---|---|
| **G1 gateway** | `src/hollow/gateway/**`, runtime mount and capability tokens in `src/hollow/host/**`, the Claude adapter's MCP wiring (`mcp_servers` built from specs and skill `hollow-mcp`), the `mcp_servers` config, the skill-script tool runner, `tests/gateway/**` |
| **G2 identity** | `src/hollow/identity/**` (`KeycloakCredentialBroker`, attestation signer and JWKS), `keycloak/realm-hollow.json`, `nix/keycloak-dev.nix` flags, compose keycloak flags, `tests/identity/**`, live verification against Keycloak |
| **G3 tickets + audit** | `services/tickets/**` (or `src/hollow_demo/tickets`), `src/hollow/store/**` audit implementations plus `migrations/0002_audit.sql`, audit API endpoints, the `skills/ticket-desk` skill and its gates, process-compose and compose services for tickets |

The lead integrates the workstreams and runs the end-to-end test. Each gate shows up as a
problem, and the audit trail must match the tickets server's records.
