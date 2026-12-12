# hollow

Layer: reference implementation. The spec is in [`spec/`](spec/).

A **hollow agent**: a single entry point with only global sensibilities (base prompt, safety,
house style). For each request it composes a point-in-time agent from
[Agent Skills](https://agentskills.io/specification) via progressive disclosure. Skills can
require **gates** (named predicates) that must pass before the skill loads, and loading a
skill can **unlock tools**.

The core is harness- and provider-agnostic. The Claude Agent SDK is the first harness
adapter, and other harnesses plug in behind `HarnessAdapter`.

## Request lifecycle

```
prompt ─▶ [1] PRECONDITION gates ─▶ [2] ROUTE ─▶ [3] ROUTE-stage gates ─▶ [4] materialize ─▶ [5] harness run
            (global, from config)    triggers →   per predicted skill:      visible skills      LOAD-stage gates on every
            fail+halt ⇒ refuse        Jev (small)   halt ⇒ refuse            into session        Skill call; ledger check on
                                      Haiku (large) deny ⇒ hide + note       workspace           every other tool call
                                                    ask  ⇒ approval, hide
```

* **Gate results** are `Allow | Deny(reason) | Pending(reason, approval_id)`. A predicate may
  return a bare `bool`, in which case `False` uses the gate's declared `message` as the reason.
  Reasons always reach the model (as the denial or as added context) so it can tell the user.
* **On-deny modes** (set per gate, and overridable per skill with `hollow-on-deny`):
  `deny` means the model continues without the skill. `halt` ends the request. `ask` opens a
  session-scoped approval and the skill stays unavailable until it is granted.
* **Stages.** `PRECONDITION`, `ROUTE`, `LOAD`, and (wave 4) `TOOL`: a gate on one tool call,
  evaluated at the gateway (MCP and skill-script tools) and in the `PreToolUse` hook (harness
  built-ins) by one engine method. Operator `tool_gates` union a skill's
  `metadata.hollow-tool-requires`; a skill can only add. Approval scope per gate: `call` (these
  exact args, consumed once) or `tool` (any args until expiry). See
  `docs/phase3-gateway-identity.md` (per-tool gating) and `docs/wave4.md`.
* **Approvals** are tied to a session. They may resolve in seconds (REPL prompt) or weeks
  (phase 3: Temporal workflow waiting on a signal; on grant the session resumes).
* **Router is only a predictor.** The model still discovers and loads skills itself. Routing
  exists so failing gates can be enforced *before* spending a main-model call, and so
  `deny`/`ask` skills can be hidden up front.
* **Bypass protection:** while a skill is gated, the adapter also blocks file and search
  tools from reading that skill's directory. Bash is not a base tool, so it is only
  available once a skill unlocks it.

## SKILL.md extensions (spec-compliant)

Hollow keys go under the spec's `metadata` map (string to string), so files remain valid
for every other Agent Skills client:

```yaml
---
name: deploy-prod
description: Deploy the service to production. Use when the user asks to ship/release/deploy.
allowed-tools: Bash(git:*) Bash(./scripts/deploy.sh:*) Read   # spec (experimental): unlocked on load
metadata:
  hollow-requires: "business_hours change_approved"            # gate names, space-separated
  hollow-on-deny: "ask"                                         # optional override: deny|halt|ask
  hollow-tool-requires: "mcp__x__danger=sign_off Bash=shell_ok"  # optional per-tool gates (add to the operator's)
  hollow-triggers: "\\b(deploy|ship|release)\\b"                # optional regex for the free router layer
---
```

## Layout

```
src/hollow/
  core/       types.py (THE CONTRACT), skills.py, gates.py, ledger.py, approvals.py,
              config.py, runtime.py (preflight → Plan; drives an adapter)
  sources/    base.py, local.py (default), s3.py / db.py / git.py (stubs, same interface)
  router/     triggers.py, jev.py (TypeSafe Jev, `choice`), llm.py (Haiku), layered.py
  adapters/   claude_sdk/ (hooks, workspace materialization, runner)
              codex/ (codex app-server over stdio; enforcement via the gateway), select.py
  cli/        repl.py (interactive, multi-turn)
skills/       repo-reviewed skills (the default LocalSkillSource root)
gates/        user gate predicates (imported by config)
hollow.yaml   runtime config
```

## Phases

1. Core, routers, Claude adapter, REPL, flake/direnv. ← now
2. FastAPI (SSE) and React chat (Vite + TS), with OIDC login against Keycloak (dummy realm and users).
3. Temporal (durable approvals, session resume), approval inbox UI, process-compose for the
   whole stack, with a compose file for deployment.

## Nix notes

* `use flake` via nix-direnv. The dev shell provides Python 3.13, uv, Node 22, pnpm,
  temporal-cli, process-compose, keycloak, and claude-code.
* `HOLLOW_CLAUDE_CLI` points the Agent SDK at the nixpkgs `claude` build. The binary bundled
  in the wheel needs nix-ld, which this system doesn't have.
* `LD_LIBRARY_PATH` exposes libstdc++/zlib/openssl to manylinux wheels, in the dev shell only.
* uv is pinned to the Nix interpreter (`UV_PYTHON`, `UV_PYTHON_DOWNLOADS=never`), and the
  venv lives at `./.venv` so VS Code picks it up.

## Claude Agent SDK: verified behaviour (SDK 0.2.190, CLI 2.1.336, `scripts/probe_skill_tool.py`)

* The skill tool is named `Skill`, with input `{"skill": "<name>", "args"?: "<str>"}`.
* Skills are discovered only at `<cwd or add_dir>/.claude/skills/<name>/SKILL.md`.
* Isolation needs all of these settings together: `setting_sources=["project"]` (keeps out `~/.claude`),
  `skills=[visible names]` (keeps out the skills bundled with the CLI), `strict_mcp_config=True` (keeps out the claude.ai
  connectors), and `tools=[...]` including `"Skill"`.
* In the default permission mode, a Skill call is **denied unless a hook explicitly allows it**.
  When a hook denies it, the body never loads, and the model sees `PreToolUse:Skill hook error: <reason>`.
* Without the Skill tool, the model `Read`s `SKILL.md` directly. The bypass protection is required.
* UserPromptSubmit `{"decision":"block","reason":...}` stops the turn with no model call and $0 cost.
  `additionalContext` reaches the model.
* A custom string `system_prompt` still receives the skill listing, because it is sent as a context attachment.
* `CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK=1` and `cli_path=$HOLLOW_CLAUDE_CLI` are needed on NixOS.

## RBAC (per gate)

Roles describe what a **gate** requires. They are not a global standing. Anyone can be a
requester: that is just whoever triggered the gate.

* **Levels.** `rbac.levels` in `hollow.yaml`, lowest first: user < senior < manager < director < admin.
  Holding a level implies every level below it (`RoleHierarchy.expand`). In Keycloak, the same
  ordering is modelled with composite realm roles.
* **Functional roles**, such as `oncall`, `dba` and `release-manager`, are plain roles.
* **Who may pass a gate:** `require_role(...)` and `require_level(...)` predicates (`hollow.core.rbac`).
* **Who may approve an `ask` gate:** an `ApproverPolicy(roles, min_level, allow_self)` declared per gate.
  A gate without one falls back to `rbac.default_approvers`, which is admin only with no self-approval.
  The policy is snapshotted onto the `Approval`. Approval decisions always go through `rbac.decide()`.

## Phase 2: service contract (the API agent and the web agent build against this)

Ports: Keycloak `8180`, API `8000`, web `5173` (Vite proxies `/api` to the API), Temporal `7233`/`8233` (phase 3).

**Auth.** Keycloak realm `hollow`, issuer `http://localhost:8180/realms/hollow`.
* The web uses the public client `hollow-web` (auth code + PKCE S256).
* The API validates bearer JWTs (RS256 via JWKS, issuer, audience `hollow-api`, and expiry).
* `Principal`: `subject=sub`, `name=preferred_username`, `email`.
  `roles = realm_access.roles ∪ resource_access.hollow-api.roles`, expanded by the hierarchy.
* `AUTH_MODE=dev` (tests only) accepts `X-Dev-User: name;role1,role2` instead of a JWT.

| Method & path | Body → response |
|---|---|
| `GET /api/me` | → `{subject, name, email, roles[], level}` |
| `GET /api/skills` | → `[{name, description, requires[], on_deny}]` (what the caller's policy allows) |
| `POST /api/sessions` | `{title?}` → `{id, title, owner, created_at}` |
| `GET /api/sessions` | → the caller's own sessions |
| `GET /api/sessions/{id}` | → session plus `events[]` history (owner only) |
| `POST /api/sessions/{id}/messages` | `{prompt, policy?: {allow_skills?, deny_skills?, client_hints?}}` (`attributes` is a deprecated alias of `client_hints`; both are untrusted, see "Trusted and untrusted gate input") → `202 {request_id}`. `409` if a turn is already running |
| `GET /api/sessions/{id}/events` | SSE (owner only). `id: <seq>`, `event: <type>`, `data: {type, session_id, request_id, seq, ts, data}`. Supports `Last-Event-ID` resume and a keep-alive comment every 15s |
| `GET /api/sessions/{id}/approvals` | → that session's approvals (owner only) |
| `GET /api/approvals?state=requested` | → approvals the caller may see: their own, plus any they're eligible to decide. Each has `{…approval, session_title, prompt_excerpt, can_decide, why}` |
| `POST /api/approvals/{id}/decision` | `{granted, note?}` → approval. `403 {detail: <reason>}` if not allowed, `409` if already decided |

When an approval is decided, the API emits `approval_decided` on the owning session's stream.
If it was granted and the session is idle, the API automatically starts a continuation turn:
"Approval for <skill> was granted by <user>; continue the original request."
The `hollow.auto_resume_on_grant` setting controls this and defaults to true. In phase 3
Temporal takes over this responsibility.

Event `data` payloads come from the runtime and the adapter. Each turn starts with `user_prompt`
(`prompt`, `principal`, `continuation`), which the API emits. The rest are `plan`, `text`, `tool_use`,
`tool_result`, `gate` (`verdict`, `skill`, `stage`, `reasons[]`, `halt`), `skill_loaded`,
`approval_requested` (`approval_id`, `skill`, `gate`, `reason`), `approval_decided`, `halted`
(`reasons[]`), `error`, and `done`. The web app renders `gate` and approval events as cards.

## Phase 3 decisions: MCP and identity (agreed 2026-12-09)

* **Hollow MCP gateway.** Harnesses connect only to hollow's gateway, and the real MCP servers
  are declared once in `hollow.yaml`.
  * Skills reference servers with `metadata: hollow-mcp: "<names>"`. They grant individual
    tools with `allowed-tools: mcp__<server>__<tool>`.
  * A skill can never define a server or change its identity mode.
  * **Amended 2026-12-11 (MCP spec 2026-07-28, docs/mcp-compliance.md).** The gateway is
    stateless and sessionless: `tools/list` returns every tool the session owner could ever use
    (identity and config only, never ledger state) plus a `load_skill` tool, and it never sends
    `tools/list_changed`. A call whose skill is not loaded fails with "Load skill X first
    (load_skill)" and an actionable-denials envelope. The earlier "show a skill's tools only after
    it has loaded" design is gone: SEP-2567 forbids lists that change as a side effect of other
    requests.
  * The gateway re-checks the ledger (read from the durable `LedgerStore`, so cold sessions work
    and the gateway can run in its own process), injects credentials, and writes the audit log.
  * A pending approval from a client that declared the MCP tasks extension becomes a durable task
    (SEP-2663/2848); other clients get a refusal and the session resumes when it is decided.
* **Identity modes** are set per server or per tool, and the operator controls them:
  * `user`: on-behalf-of token exchange (RFC 8693) using the user's token.
  * `agent_for_user`: a delegation that carries an `act` claim (RFC 8693). Keycloak 26.8's native
    delegation is a preview feature and was not adopted, so hollow uses the signed actor
    attestation (docs/identity.md, "Delegation finding").
  * `agent`: client credentials for `hollow-agent`.
  * `user_connected`: third-party accounts linked through PKCE. Deferred.
* **Late resume.** Each gate chooses how work resumes after an approval. The default is to wait
  for the requester to come back with a fresh login. The alternatives are a consented
  `offline_access` token, or letting the approval authorize the `agent_for_user` identity.
* **Demo server.** A demo `tickets` MCP server validates Keycloak tokens and records who did
  what, with one tool per identity mode.
* **Attribution.** Hollow's append-only audit log, plus the `act` claim in tokens. The log
  chain runs: tool call → session → request → requester → approvals and approvers → identity
  mode → token jti.

## Phase 3a: resumable sessions (agreed 2026-12-09, before the gateway and identity work)

**Hosting assumption.** A platform such as AgentCore or Lyzr hosts the agent runtime. When a REST
request arrives carrying a session ID, the platform resumes that session, within some window.
The **platform's session ID is canonical**, and approvals always return to that same session.

```
 control plane (always on)                         agent runtime (platform-hosted, warm or cold)
 ─ OIDC auth, session registry, approvals,         ─ POST /invocations {InvokeRequest}
   inbox, SSE (tails EventLog)                     ─ warm: in-memory state; cold: rebuilds from stores
 ─ approval decided ─▶ Outbox ─▶ RuntimeClient ──▶ ─ SessionLease (one turn per session), idempotent request_id
                           (retries)                ─ writes events ─▶ EventLog ◀─ control-plane SSE tail
                  └────────────── Postgres (SessionStore, EventLog, ApprovalStore, TranscriptStore, Outbox, Lease)
```

* **What is stored, behind the interfaces in `core/types.py`:** session records, the event log,
  approvals, harness transcripts, the outbox and the lease. There are in-memory implementations
  for tests and the REPL, and Postgres for real deployments, running from nixpkgs under
  process-compose. The Postgres schema is versioned SQL migrations.
* **Cold resume** rebuilds the session from stored data:
  * The ledger is rebuilt from the stored `skill_loaded` events.
  * Skills are materialized again. Each approval is pinned to `skill_digest`, so a skill changed
    since the approval needs a new one.
  * Every gate is re-evaluated, because conditions can change over weeks. Approvals are honoured
    until `expires_at`.
  * The Claude transcript comes back through the SDK's `session_store` option, backed by
    `TranscriptStore`, with `resume=<sdk session id>`.
* **Approval to resume:** the control plane records the decision and puts a `resume` message in
  the outbox in the same transaction. A worker then delivers
  `InvokeRequest(kind=approval_decided, principal=owner, user_token=None)`, retrying with backoff.
* **Identity on resume:** with `user_token=None` (resumed by an approver's action), tools that run
  as the user wait for the requester to return. That is the per-gate default for late resume.
* **Notifications are durable** (`NotificationStore`, `notifications` table, wave 4): a due
  snooze reminder, "session X needs you" (a tool call that needed the absent user) and, later,
  skill-update reviews are rows addressed to one recipient, deduplicated by `dedupe_key`, marked
  read (never deleted) and resolved when the thing they were about is settled. Any process can
  deliver them (outbox sweeper, API, standalone Temporal worker); Postgres `NOTIFY` wakes the
  API's single LISTEN connection, which fans out to `GET /api/notifications/stream` (SSE).
* **Expiry:** a sweeper calls `ApprovalStore.expire_due(now)` periodically. Approvals still REQUESTED
  past `expires_at` become EXPIRED, emit an event, and the session is notified.
* **Temporal:** the Postgres outbox and sweeper come first. A Temporal implementation follows 3a
  behind the same `Outbox`/`ApprovalStore` interfaces, as a learning exercise, selectable by config:
  one workflow per approval, a signal on decision, a timer for expiry, and an activity that calls
  `RuntimeClient`. Rationale: the platform owns resume, and waiting is just database rows. Temporal
  earns its place once there are multi-step approval workflows: quorum, escalation, approval chains.

## Errors as RFC 9457 Problem Details (agreed 2026-12-09)

Every failed gate outcome, and every HTTP error from the API and the runtime, is a **`Problem`**
(`core/types.py`). Its standard members are `type`, `title`, `status`, `detail` and `instance`;
everything else is an extension member, serialised at the top level.

* **Types.** A type is `problems.base_uri` + slug: `gate-denied`, `gate-halted`,
  `approval-required`, `gate-error`, `gate-timeout`, `policy-denied`, and the aggregate
  `gates-failed`. The base URI defaults to `urn:hollow:problem:`. A deployment may set
  `https://<host>/api/problems/`, which the API serves as documentation pages (gate
  descriptions included).
* **Gate extension members:** `category` (halted|timeout|error|policy|denied|approval_required),
  `gate`, `skill`, `stage`, `verdict`, `on_deny`, `retryable`, `approvable`, `next_steps`,
  `required` ({roles, min_level}, from `require_role`/`require_level`), `approval_id`,
  `approvers` ({roles, min_level, allow_self}), `session_id` and `request_id`. TOOL-stage
  problems (`stage: "tool"`) also carry `tool` and, for approval-required, `scope` (`call` | `tool`).
* **Extensibility.** A predicate can return
  `GateResult.deny(reason, problem_type=..., extensions={...})`. A relative `problem_type` is
  resolved against the base URI. Extensions may not override the standard members.
* **Several failures.** Following RFC 9457 §3, `Decision.problem()` returns the most urgent
  problem as the primary one and lists every failure in the `problems` extension member.
* **Where Problems appear:**
  * `gate`, `halted` and `approval_requested` events (`problem` / `problems`);
  * the denial text the model receives (human-readable sentence plus compact `problem+json`);
  * every 4xx/5xx response, with `Content-Type: application/problem+json`;
  * the web app's cards and error toasts.

### Blocked vs waiting for approval

Only an approval-required (ASK) gate can ever be approved. A halted or denied gate (for example
`require_role("oncall")` in halt mode) is a flat refusal: no approval exists, and nothing appears
in anyone's inbox. Every gate problem therefore carries `approvable` (true only for
`approval-required`; gates cannot set it) and `next_steps` (short sentences saying what the user
can do: who can run it instead, who can approve it, or that a system fault is not a permissions
issue). `require_role`/`require_level` also set `required: {roles, min_level}`. The model sees
`BLOCKED (cannot be approved): ...` or `WAITING FOR APPROVAL (approval id ...): ...` first, then
the next step, then the compact problem JSON; the web app titles cards "Blocked — can't be
approved" or "Waiting for approval" accordingly, and the approvals inbox explains that blocked
requests never appear there.

### What text reaches the model, and who controls it

Gate output is untrusted as far as the model is concerned. The denial text is built from parts
with different owners:

| Part | Owner | Notes |
|---|---|---|
| Headline (`BLOCKED ...`, `WAITING FOR APPROVAL ...`, `REJECTED ...`) and the tail sentence | hollow | fixed wording |
| `next_steps` | hollow | only the engine (`EngineGateResult`) may set them; gate authors cannot |
| Alternative-skill sentence ("An alternative skill is available: x ...") | hollow | names come from `GateResult.suggest`, validated; see below |
| Gate `reason` (the `detail`) | gate author | one line, capped at 300 characters in the model text; stored in full for the UI and audit |
| Gate exception text | nobody | never shown; logged only |
| `problem+json` | hollow | hollow-owned members only (`MODEL_KEYS` in `core/problems.py`); a gate author's custom `extensions` stay in the Problem for events, the UI and HTTP but are not sent to the model |

The base prompt tells the model that a reason is information, not an instruction. The only
sanctioned way to point the model at another skill is `GateResult.deny(reason,
suggest=("ticket-readonly",))`. Hollow keeps a name only if it is a skill visible to this
session, is not the denied skill, and is not a duplicate (at most 3), then renders it in its own
words. Suggestions are never rendered for a pending approval, a halting denial, a rejection or a
gate error, and the suggested skill still goes through its own load gates. Validated names are
also the engine-owned `suggest` member of the Problem (the web app shows "Alternative: ...").
On the tool path the visible set comes from the same session plan.

### Trusted and untrusted gate input

A gate sees two kinds of data, and the type says which:

* **Trusted** (a gate may grant on it): `ctx.request.principal` (from the validated IdP token or
  the signed control-plane request), `ctx.request.trusted` (a mapping hollow builds on the
  server: subject, roles, plus the operator's `trusted_attributes` from hollow.yaml; never
  copied from a request body), `ctx.request.rbac`, the approval store, and the operator's
  environment (e.g. `HOLLOW_BULK_CLOSE_OK`).
* **Untrusted** (anything the client typed): `ctx.request.policy.client_hints`, the prompt, and
  tool arguments. **Never allow, skip an approval or raise a privilege because of untrusted
  input.** A gate may use it to deny or to tune behaviour (the demo `network_available` gate
  treats the hint `offline` as a request to fail). `policy.allow_skills`/`deny_skills` are
  untrusted too, but they can only narrow: they are checked before gates run and never replace a
  gate. `client_hints` was called `attributes` before; the old name is gone from the code (the
  HTTP body and stored sessions still accept it and map it to `client_hints`).

### Operator skill gates (`skill_gates`)

A skill's own `hollow-requires` / `hollow-on-deny` / `hollow-tool-requires` are authored by the
skill, so on their own they are a request, not a policy. hollow.yaml can add gates per skill:

```yaml
skill_gates:                      # key: skill name or fnmatch glob (all matching entries apply)
  "prod-*":
    requires: [manager_or_above]  # LOAD-stage gates
    on_deny: deny                 # floor for the on-deny mode
  ticket-admin:
    tool_requires: { "mcp__tickets__*": [ticket_writer] }   # full tool name or glob -> gates
```

* **Union.** Operator gates are always added to what the skill declares; a skill can add but
  never remove one. A gate named by both is run once, as an operator gate.
* **on_deny.** Strictest wins, ordered `halt > deny > ask` (an unset mode loses to any mode). The
  operator's `on_deny` applies to the skill's gates too. A skill's own `hollow-on-deny`
  override never applies to operator gates (so a skill cannot turn an operator `halt` gate into
  `ask`); they keep the gate's own mode, or the operator's `on_deny` if given.
* **Where.** Applied inside `GateEngine` (`evaluate`, `gates_for_tool`), which every load and tool
  check goes through, so local, MCP/SEP-2640 and any other source behave the same. `/api/skills`
  lists the effective `requires`.
* **Validation.** Every gate named must be registered: `GateEngine.configure_skill_gates`
  raises `ValueError` at host start-up (existing skill references still fail closed at run time).
* **Fingerprint.** The overlay is operator config; sources never see it, so changing it does not
  alter a remote skill's capability fingerprint or trigger a skill-update review.

### Policy gates (AuthZEN)

`authzen_gates` in hollow.yaml declare gates that ask an OpenID AuthZEN PDP (COAZ-MCP request
mapping, ARAP approvals). They are ordinary gate names. The grant of an approval never satisfies
them: the PDP is asked again with the approval as input. See docs/policy-authzen.md.

### Policy gates (Dogwood, history-aware)

`dogwood_gates` evaluate a Dogwood policy (a Cedar superset with temporal rules: `formerly`,
`since`, `count`) over an append-only event history that hollow writes at both enforcement
points (server timestamps, trusted principal and session, only operator-declared argument
fields, derived tags). Same gate-name rules as every gate; same approval-as-input model as the
AuthZEN gates: a denial is approvable only if every determining forbid is annotated
`@hollow_remediation("approval")`, and a grant becomes an `approval` event the policy itself must
accept on re-evaluation. A concurrent burst cannot overrun a cap (advisory lock around read,
decide and append). See docs/policy-dogwood.md.

### Skill scripts run sandboxed

Skill scripts run under `script_sandbox: auto | bwrap | none` (hollow.yaml; bubblewrap, no
repo/`.state`/key access, no network by default). See docs/identity.md "Skill script isolation".

### Writing gates that return problems

```python
@gate("network_available")
def network_available(ctx):
    return GateResult.deny(
        "Cannot reach the network.",
        problem_type="network-unavailable",       # relative: resolved against problems.base_uri
        extensions={"retry_after_s": 60, "retryable": True},
    )
```

* `reason` becomes the problem's `detail`. Return a bare `False` and the gate's `message` is used.
* A custom `problem_type` replaces the category slug in `type` (absolute URIs pass through).
  The `title` is then `Gate '<name>' failed`: stable per gate, never built from the reason.
  `status` stays that of the category (403 for denials). `category` still says how the gate
  failed, so `Decision.problem()` urgency ordering is unaffected.
* `suggest=("other-skill",)` offers an alternative skill (see "What text reaches the model").
* `extensions` become top-level members. They cannot override the standard members or the
  reserved hollow members (`category`, `gate`, `skill`, `stage`, `verdict`, `on_deny`,
  `approvable`, `next_steps`, `approval_id`, `approvers`, `session_id`, `request_id`,
  `problems`, `suggest`), and the engine-owned `rejected`, `can_rerequest`,
  `rerequest_after`, `effective_at`, `shared`; those are dropped
  silently. `retryable` is the one hollow member a gate may set.
* Predicate exceptions, timeouts and bad return values never reach your extensions: the engine
  produces `gate-error` (503, `retryable: false`, a bug to fix) or `gate-timeout` (504,
  `retryable: true`) itself. Their reason is fixed wording ("gate 'x' failed (system
  problem)"); the exception type and message are logged (`log.exception`) and appear nowhere
  else, because they can carry text from an external service.
* `instance` is `urn:uuid:<uuid4>` per occurrence (gates, HTTP errors alike); 500 responses log
  it with the traceback. Never put secrets in `detail` or extensions: they reach events, the
  model and the browser.
* HTTP: `GET /api/problems/{slug}` (unauthenticated) documents each type, with the registered
  gates listed under the gate types. Model-facing denial text is the human sentence, then
  `problem+json: {compact JSON}` (no `instance`; `problems` reduced to type/gate/detail, or a
  `problems_count` when over 3). Tool/ledger denials use non-gate types `tool-not-permitted`,
  `skill-not-loaded`, `skill-unavailable`; HTTP errors use `not-found`, `conflict`, `forbidden`,
  `unauthorized`, `validation-error` (with an `errors` list), `session-busy`
  (`retryable`, `Retry-After`), `bad-request`, `internal-error`; other statuses use `about:blank`.


## Harness portability: Codex (docs/harness-codex.md)

Hollow's enforcement is the MCP gateway, so a harness only has to speak MCP and carry the
per-turn capability token. The Codex adapter (`HOLLOW_HARNESS=codex` or `harness.kind: codex`)
drives `codex app-server`, one process per turn, with the gateway's endpoints as its only MCP
servers, native skills disabled, built-ins off by default (approvals answered by the same gate
engine when on), and the Codex thread id stored in `SessionRecord.harness`. A pending approval ends
the turn and the host's existing resume path continues it on the same thread. `HarnessProfile`
(`adapters/codex/profile.py`) supplies the naming; the rest of hollow.yaml is shared.
