# Phase 3: MCP gateway, identity modes, audit

Layer: reference implementation (identity modes and the tickets demo are demonstration). The spec is in [`spec/`](../spec/).

These are the decisions agreed with the user on 2026-12-09, recorded in DESIGN.md under
"Phase 3 decisions". This file is the build spec. The contract types (`IdentityMode`,
`McpServerSpec`, `Credential`, `CredentialUnavailable`, `CredentialBroker`, `AuditRecord`,
`AuditLog`) are at the end of `src/hollow/core/types.py`.

## Shape

```
harness (Claude CLI, Codex, ...) ──MCP/HTTP──▶  hollow gateway (stateless; in the runtime process or its own)  ──MCP/HTTP + token──▶ downstream MCP
   tools: mcp__tickets__create_ticket       /mcp/<server>   capability token → session from the stores   tickets-mcp (validates Keycloak JWT)
          mcp__skills__release_notes__...   /mcp/skills     ledger re-check → broker → audit
          mcp__skills__load_skill
```

* **Placement.** The gateway is an ASGI app mounted in the **runtime** (`hollow.host.http`), at
  `/mcp/<server>`. It keeps no per-connection state: every request is resolved from the stores
  (`StoreSessionResolver`: session record, `LedgerStore`, approvals, skill sources), so it serves
  cold sessions and could run as a separate process over the same Postgres. A warm adapter may
  lend its live turn (`LiveTurns`: the turn's request context with the user token, and its event
  stream), but nothing depends on it. The harness reaches the gateway over HTTP. This keeps it
  harness-agnostic: anything that speaks MCP can use it.
* **Session binding.** For each turn the runtime issues a short-lived **capability token**: an
  HMAC over (session_id, subject, request_id, expiry) using the runtime secret. The adapter puts it in
  each MCP server entry as `Authorization: Bearer …`. The gateway rejects calls with a missing,
  expired or other-session token, and refuses (as "session does not exist") a token whose
  `sub` is not the owner of the session it names, so one session can never use another
  session's tools or identity. The token replaces `Mcp-Session-Id`, which the 2026-07-28 wire
  removes (SEP-2567).
* **Names.** Each downstream server is registered with the harness under its **own name**,
  pointing at `/mcp/<name>`. Tool names therefore stay `mcp__<server>__<tool>`, and skill
  authors write exactly that in `allowed-tools`. The harness doesn't know a gateway exists.
* **Visibility.** `tools/list` returns every tool a skill the session owner may see
  (policy) names in `allowed-tools`, plus the built-in `load_skill` tool on `/mcp/skills`. It
  depends on identity and configuration only, never on the ledger, so it is the same before and
  after a skill loads and the gateway never sends `list_changed` (SEP-2567). Every call
  re-checks the ledger (from the durable store): a call to a tool whose skill is not loaded fails
  with "Load skill X first (load_skill)", and `load_skill` runs the skill's LOAD gates, records
  the unlock and returns SKILL.md and the file list. 2025-11-25 clients get the same list (the
  old gateway could not send `list_changed` over its stateless transport either).
* **Skill scripts as typed tools.** A built-in `skills` server exposes the scripts of loaded
  skills that declare a schema: `scripts/<name>.py` plus `scripts/<name>.tool.json`, holding
  `{description, input_schema, argv?, stdin?}`. A skill may contain extra files, so this stays
  within the spec. The tool name is `mcp__skills__<skill>__<script>` (hyphens become
  underscores), and the script runs in the session workspace with a timeout. This replaces
  fragile `Bash(prefix:*)` patterns. The skill lists the tool in `allowed-tools`, and Bash is
  no longer needed.
* **Skill to server references.** `metadata: hollow-mcp: "tickets"` declares which servers a
  skill needs, so the adapter registers only those (plus `skills`) for the session.

## Per-tool gating (wave 4, `Stage.TOOL`)

The capability ledger decides whether a tool may be used at all. A **TOOL-stage gate** decides
whether *this call* may go ahead. Gating a skill's load is too coarse when one skill holds both a
harmless tool (`whoami`) and a dangerous one (`close_stale_tickets`).

* **Declaration (union).** For a call the engine collects, then evaluates, the union of:
  * operator gates: `mcp_servers[].tool_gates` (fnmatch globs over the *bare* tool name, e.g.
    `close_stale_tickets`) and, for harness built-ins and the `skills` server, the top-level
    `tool_gates` (globs over the full name: `Bash`, `mcp__skills__*`);
  * skill gates: `metadata.hollow-tool-requires: "<tool>=<gate>[,<gate>] ..."` of the loaded skill
    that unlocks the tool (preferring one that declares gates for it; none loaded means operator
    gates only). Keys are full names (`mcp__tickets__close_stale_tickets`, `Bash`) or globs.
  A skill can only add gates. An unknown gate name fails closed (`gate-error`).
* **Enforcement points, one engine method** (`GateEngine.evaluate_tool`, returning an ordinary
  `Decision` with `stage="tool"`):
  1. `Gateway._on_call_tool` (`_tool_gate`), after `ledger.permits` and **before** the credential broker: MCP
     tools and `skills` script tools;
  2. the Claude SDK `PreToolUse` hook, for harness built-ins (`Bash`, `Read`, ...). Tools named
     `mcp__*` are not judged by the hook, so a grant is never consumed twice.
* **Approval scope** is chosen by the gate (`GateSpec.scope`, `@gate(..., scope="call"|"tool")`,
  default `"call"`). The approval key is `(session, skill, gate, tool[, args_digest])`:
  * `call`: includes `args_digest` (sha256 of canonical JSON args, the same digest the audit log
    keeps). The grant is **consumed** with `ApprovalStore.consume` and counts as absent afterwards.
    A retry with different arguments needs a new approval.
  * `tool`: key has the tool only; any arguments until the grant expires; never consumed.
  Standing approvals, re-requests (the chain is per key), scheduled grants, deadlines, reminders
  and the stale-skill-digest rule apply unchanged. A standing approval at a `call` gate still
  produces one real, single-use grant per call.
* **When a `call` grant is consumed.** Evaluation never consumes. The enforcement point calls
  `GateEngine.consume(decision, ctx)` immediately before it performs the call: in the gateway that
  is after the credential lookup (a failed lookup, e.g. `waiting-for-user`, must not burn an
  approval) and just before the downstream `call_tool` / script run; in the hook it is at the
  allow, the last point before the harness runs the tool. `consume` is atomic: of two concurrent
  identical calls exactly one proceeds, the other gets a `gate-denied` problem ("already used")
  and fails closed. If the downstream call then fails the grant is spent (at-most-once; the
  requester asks again).
* **Pending.** The model gets `WAITING FOR APPROVAL ... then stop` text (the same shape as a
  pending LOAD gate) and the turn ends when the model stops. The session emits a `gate` event
  (`stage: "tool"`) and an `approval_requested` event with `tool`, `scope` and `tool_args`. On
  grant the resume continuation says "Approval to run tool X was granted by N. Retry that exact
  tool call ... with exactly the same arguments" (`call` scope) or "Retry that tool call" (`tool`).
* **Privacy.** The approval row stores `tool` and `args_digest`, plus, for `call` scope, the full
  arguments for call binding (`approvals.args`, migration 0010; never shown to approvers, never
  logged) and the operator-declared `call_details`. `tool_args` appear solely
  in the owner-only event log (like `user_prompt`) and are handed to the summarizer, which
  describes the call under the same no-quote/no-PII rules (output is also rejected if it quotes
  the args). Approver and requester views show `tool` and `scope` (`call` = "this exact call,
  once", `tool` = "this tool for the session"), never the digest and never arguments, except operator-declared `approver_fields` (`call_details`, docs/approvals-v2.md section 4).
* **Problem members** (RFC 9457 extensions on tool-stage gate problems): `tool` (full tool name)
  and, when approval is required, `scope` (`call` | `tool`). `stage` is `"tool"`.
* **Audit.** Every TOOL-stage outcome writes an `AuditRecord`: allowed (with the consumed grant in
  `approval_ids`), `denied`, and `pending` (migration `0007`), which carries the
  `approval-required` problem (`approval_id`, `approvable`).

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
