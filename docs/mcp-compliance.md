# MCP compliance (spec 2026-07-28)

Layer: reference implementation. The spec is in [`spec/`](../spec/).

Hollow's MCP gateway (`hollow.gateway`) is the portable enforcement point for any MCP-capable
harness: the Claude adapter and the Codex adapter (docs/harness-codex.md) both use it. This page lists which SEPs it
implements, how, and where it deviates. Primary sources are linked at the end.

## At a glance

| Spec | Status of the spec | Hollow |
| --- | --- | --- |
| SEP-2567 sessionless MCP | Final (2026-07-28) | Implemented. No `Mcp-Session-Id`, no per-connection state, unconditional lists, "do X first" errors. |
| SEP-2575 stateless protocol (per-request version and capabilities) | Final | Provided by the `mcp` SDK 2.3.0 (`protocol_version`, `_meta` client capabilities, `server/discover`). The gateway reads the tasks capability from each request. |
| SEP-2663 tasks extension | Final | Implemented for `tools/call`: `resultType: "task"`, `tasks/get`, `tasks/update` (no-op ack), `tasks/cancel`. Not implemented: `notifications/tasks` and `subscriptions/listen` task ids (both are MAY). |
| SEP-2848 out-of-band approval (ext-auth `out-of-band-approval`) | Draft | Implemented in the form below. |
| SEP-2643 actionable denials (ext-auth `actionable-denials`) | Draft | Envelope on every gateway refusal. Hint types: `task` and one hollow-defined type. |
| SEP-2640 skills extension | Draft | Client side implemented, with deviations in "Deviations from SEP-2640". Default trust mode `strict` follows its approval MUSTs. |
| RFC 8785 JCS | RFC | `hollow.core.jcs`: canonical arguments and digests, duplicate member names rejected. |

## Protocol versions and negotiation

The SDK serves both wires from one endpoint.

* **2026-07-28 clients** send version, client info and capabilities in every request's `_meta`
  (no `initialize`). They get the unconditional list, the envelope, and, if they declared
  `io.modelcontextprotocol/tasks` in `_meta["io.modelcontextprotocol/clientCapabilities"].extensions`
  on that request, tasks for pending approvals. `server/discover` advertises both extensions
  (`io.modelcontextprotocol/tasks`, `io.modelcontextprotocol/actionable-denials`).
* **2025-11-25 clients** (handshake, stateless HTTP transport) keep working. They get the
  same list and the same refusals; the envelope is in `_meta` and ignored by clients that do not
  know it. They never get a task (a server MUST NOT return one to a client that did not declare
  the extension, and 2025-11-25 has no such declaration). The earlier gateway already
  could not send `tools/list_changed` over its stateless transport, so there is no
  session-filtered list to preserve: the list was already "a superset of what the ledger permits"
  and is now the same set minus the ledger term. The old "session not active (cold)" refusal is
  gone: cold sessions are served.

## SEP-2567: sessionless

* **State lives in the stores, keyed by the hollow session id.** `LedgerStore` (migration 0011)
  holds the loaded skills and the tool patterns each unlocked; `ApprovalStore` holds approvals
  and their use (`consumed_at`); `TaskStore` (0012) holds tasks. Memory and Postgres
  implementations behave identically (`tests/store/test_ledger_tasks.py`).
  "Consumed approvals" are recorded on the approval row, which is the single source of truth.
* **The request carries the session.** The capability token is `v1.<payload>.<HMAC>` over
  `{sid, sub, rid, exp}`. `sub` is the owning principal. The gateway resolves the session from
  the stores and refuses a token whose `sub` is not the owner with the same problem as an unknown
  session id (`session-owner-mismatch` / `session-unknown`, both "this hollow session does not
  exist"), so it cannot be used to probe for other users' sessions.
* **Lists never depend on the ledger.** `tools/list` returns the tools that a base tool or a
  skill the owner may see (policy: `Policy.allow/deny_skills`) names in `allowed-tools`, plus
  `load_skill` on `/mcp/skills`. It varies only by the authorization presented (the owner's
  policy) and configuration. Nothing a request does changes it.
* **The recommended pattern.** A call to a tool whose skill is not loaded returns
  `isError: true` with hollow's fixed wording, "NOT LOADED: Load skill 'X' first (load_skill) to
  use '<tool>'", the existing `problem+json` line and `next_steps`, plus the envelope below.
  A tool no visible skill unlocks, or a call whose arguments the loaded skill's patterns do not
  permit, is `unavailable`.
* **The Claude adapter** keeps its native `Skill` tool and writes the same unlock through to the
  `LedgerStore`; before judging a denied built-in call it adopts skills the gateway unlocked.
  The in-process `SessionProvider` is replaced by an optional `LiveTurns` overlay that only lends
  the running turn's user token and event stream. A separate gateway process needs the same
  stores, skill sources and runtime secret (see "Not done").
* **Limits of the cold request context.** Without a running turn there is no user token (`user`
  identity mode waits for the user, as for an approver-resumed turn), and the principal is the
  stored session owner (roles as of session creation).

## `load_skill`

`load_skill {skill}` (on `/mcp/skills`; full name `mcp__skills__load_skill` in Claude Code) calls
`hollow.core.loading.load_skill`, the same function the Claude `Skill` hook calls: LOAD-stage
gates through the engine, unlock in the ledger, record in the `LedgerStore`, events
(`gate`, `skill_loaded` / `approval_requested` / `halted`), and the same refusal text for a
denial, a rejected approval, a halt or a pending approval (tests compare the two byte for byte).
On success it returns the SKILL.md text, a file listing, and `structuredContent`
`{skill, files: [{path, size}], unlockedTools}`. It does not return other files' contents;
this is SEP-2640-style loading over a tool, not `resources/read`.

## SEP-2643: actionable denials

Every refusal the gateway makes on authorization grounds carries
`_meta["io.modelcontextprotocol/actionable-denials"] = {reason: "insufficient_authorization",
remediation, remediationHints?}`. `isError: true` results (never JSON-RPC errors for tool
refusals; the extension allows both). Mapping:

| Situation | `remediation` | Hints |
| --- | --- | --- |
| skill not loaded | `available` | `{"type": "hollow.load_skill", "tool": "load_skill", "arguments": {"skill": X}}` per unlocking skill (only skills the owner may see) |
| gate pending, client declared tasks | `available` (on the task) | `{"type": "task"}` |
| gate pending, no tasks | `undisclosed` | none |
| blocked: failed gate, rejected approval, halt, not permitted, unknown skill, unknown session | `unavailable` | none |
| credential needs the user | `undisclosed` | none |

The envelope never names approvers, roles or anyone else. The model text keeps hollow's rules
(`core/problems.py` `MODEL_KEYS`, sanitized reasons, `suggest`); its `problem+json` line may name
the approver *roles* as before.

## SEP-2663 + SEP-2848: pending approval as a task

When a TOOL gate (or a LOAD gate through `load_skill`) is pending and the request declared the tasks
extension, the call returns `CreateTaskResult` instead of a refusal:

```json
{"resultType": "task", "taskId": "<192-bit url-safe id>", "status": "working",
 "statusMessage": "WAITING FOR APPROVAL ... (hollow's denial text, without the problem line)",
 "createdAt": "...", "lastUpdatedAt": "...", "ttlMs": 604800000, "pollIntervalMs": 5000,
 "_meta": {"io.modelcontextprotocol/actionable-denials":
   {"reason": "insufficient_authorization", "remediation": "available",
    "remediationHints": [{"type": "task"}]}}}
```

* **Durable first.** The `mcp_tasks` row (migration 0012) is written before the response is sent. It
  is the call binding: full arguments (server-side only), the tool, session and owner, the
  approval ids, the creating request id. The envelope is repeated on every `tasks/get` while the
  call has not been claimed, and is absent from then on.
* **Decision.** Any gateway instance advances a task: `tasks/get` does, the control plane calls
  `TaskService.on_decided` when an approval is decided, and a periodic `sweep` covers expiries
  and dead runners. Approval **rejected** or **expired**, or the pending deadline passed: the task
  becomes `completed` with an `isError` result, disposition
  `io.modelcontextprotocol/tool-approval-disposition: denied-not-executed` and a terminal
  envelope (`unavailable` for a decision, `undisclosed` for expiry and other causes). **Granted**:
  1. re-resolve the session (the owner must still own it) and re-check the ledger;
  2. re-evaluate the TOOL gates against current policy (an approval is never a grant);
  3. fetch the downstream credential;
  4. **claim execution**: compare-and-set of `claim_token` on the task row, exactly one winner;
  5. consume the single-use approval, comparing the stored full arguments with the task's
     arguments as JSON values (RFC 8785); a mismatch denies and leaves the approval unused;
  6. run the tool and complete the task: `completed`, `result` = the real tool result with a
     server-written outcome statement as the first content block and the disposition
     (`approved-executed`, `execution-error`, `outcome-unknown`).
  A claimed task whose runner dies is completed `outcome-unknown` at the execution deadline
  (default 600 s). `failed` is used only before the claim (JSON-RPC `-32603`).
* **No approver data to the client.** Approver identity and comments never appear in task fields,
  results or `_meta`.
* **Access.** Tasks are visible to the owner only: unknown and foreign task ids give the same
  `-32602` after the capability check; a task method without the extension capability gets
  `-32021` with `requiredCapabilities`. `tasks/cancel` cancels a pending task (a late grant then
  does nothing); cancellation of a claimed task is acknowledged and ignored. `tasks/update`
  acknowledges and ignores input (hollow asks for none).
* **Clients without tasks.** Unchanged: a refusal (`undisclosed`), and the session resumes by
  itself when the approval is decided (`resume` outbox message -> `APPROVAL_DECIDED` turn). For
  approvals a task waits on, the control plane skips that resume message because the client
  collects the outcome from the task.
* **Argument binding.** `call`-scope approvals store the full arguments (`approvals.args`, migration
  0010; never shown to approvers, never in `repr`/logs; approvers still see only
  `call_details` and the summary). `args_digest` (sha256 of the JCS form) remains the lookup index.
  The gateway also detects duplicate member names where the body first enters a trusted parser:
  a `tools/call` with them gets an `isError` result, anywhere else `-32600`.

## Deviations from the 2026-07-28 SEPs

1. **Rejection completes the task; it does not fail it.** The brief for this work said
   "rejection/expiry: `failed`". SEP-2848 and the actionable-denials extension say a refusal is an
   outcome of the call, so the task is `completed` with `denied-not-executed`; `failed` is
   reserved for JSON-RPC errors before the claim. Hollow follows the spec text.
2. **Pending without tasks is `undisclosed`, not `available`.** Without a task there is nothing a
   client can act on (the remedy is a human decision plus hollow's own resume turn), which is
   exactly what `undisclosed` means. SEP-2848 would answer `-32021` instead; hollow keeps its
   refusal-then-resume flow for those clients, as required.
3. **Tool-scope (session) grants are a hollow extension.** SEP-2848: "approvals are never
   standing grants". A `scope: "tool"` gate's approval still grants the session that tool (and
   the task completes by re-evaluation); `scope: "call"` (default) is single use and bound to
   the arguments. Operators who need strict SEP-2848 behaviour use `call` scope.
4. **Cancelling a task does not cancel the open approval** (SEP-2848 Cleanup). `ApprovalStore`
   has no cancelled state; the approval stays open until decided or expired, and the cancelled
   task is fenced against it.
5. **Binding is partial.** Stored: tool, full arguments, session, owner, approvals. Not stored:
   pinned objects and their revisions, delegated scopes, the client id and delegation chain,
   and the implementation digest; hollow's tools do not resolve server-side objects, and the
   gateway authenticates with its own capability token rather than an OAuth token. The "approver
   sees pinned identity" requirement is therefore met only for the operator-declared
   `approver_fields`.
6. **Number handling.** Integers keep exact value (JCS would round beyond 2^53) so an
   approved large integer cannot equal a different one.
7. **No `notifications/tasks`.** Clients poll `tasks/get` (`pollIntervalMs` 5 s).
8. **Hint type `hollow.load_skill` is hollow-defined.** Clients must ignore unknown hint types.
9. **Old approval rows.** Digests are now computed from the JCS form, so approvals requested
   before this change do not match new calls with the same arguments; they expire normally and
   a new approval is requested.

10. **Dogwood gates are a source of "available" denials too.** A Dogwood denial whose every
    determining forbid is annotated `@hollow_remediation("approval")` behaves like any other
    approvable gate denial for SEP-2643/2848: `remediation` is `available` (on the task) for a
    client that declared the tasks extension and `undisclosed` otherwise; a hard forbid (or a
    re-evaluated denial) is `unavailable`. The engine stays two-valued, allow or deny; PENDING is
    this enforcement point's behaviour for a remediable deny, and the approval is an input to a
    fresh evaluation (a recorded `approval` event), never a bypass. See docs/policy-dogwood.md.

## Deviations from SEP-2640 (skills over MCP)

Everything below departs from SEP-2640 on purpose, or is not done yet. `strict` (the default) has
only the ones marked "all modes". Moved here from `docs/mcp-skills.md`.

### Opt-in trust modes

* `guarded` is a Chrome-extension-style, escalation-only review: a change that adds no capability
  applies without anyone seeing it, and a held change leaves the last approved version serving.
  That violates "a different `resources` set ... MUST be treated as revoked and re-prompt"
  (content-bound approval) for every text-only edit, and again for stale-serving. It does comply
  with the `allowed-tools` MUST: every grant is approved (first sight holds anything with tools,
  and any widening is a change), only by a reviewer rather than a per-user prompt.
* `trusted` is operator-level pre-approval of the source: the operator's `trust: trusted` is
  approval for the *source*, not "that grant for that skill", so on its own it would violate the
  `allowed-tools` MUST. hollow therefore does not auto-grant: a version that adds `allowed-tools`
  entries or `hollow-mcp` servers beyond the last approved version (or on first sight) is held for
  review like in `guarded`. Everything else (text, scripts, narrowing) applies without approval,
  which violates content-bound approval and the "no implicit local execution without per-skill
  approval" MUST for scripts (they are still sandboxed and gated by hollow, but no one approved
  that skill's code). Use it only for servers you operate.
* `instructions` never grants tools (all `allowed-tools`, `hollow-mcp` servers and scripts are
  stripped, so a skill is instructions only), which satisfies the `allowed-tools` MUST trivially.
  Like `guarded` it applies text-only changes without approval (content-bound approval deviation).

### All modes

* **"The user" is a reviewer.** Approval is per deployment: an admin (or the configured
  `reviewers`) approves for everyone, not each end user separately.
* **Files are fetched at listing time.** SEP-2640 says hosts "MUST NOT retrieve a skill's files
  ahead of need, whether on connection, on listing, or at approval". hollow fetches and verifies
  the files of a new or changed skill at refresh, because its bundle digest, the capability diff
  and the policy rewrite need the bytes. Nothing is put in front of the model before approval and
  loading. Fixing this means a manifest-based version identity (digest of the `resources` set) and
  fetch-on-load, which is a larger change.
* **Approval is bound to the bundle after policy.** The version digest is `compute_digest` of the
  files hollow serves (after `allowed_servers` and `hooks` are applied), not of the remote
  `resources` set. A remote change that policy erases entirely (for example only adding a dropped
  server) gives the same version and no re-prompt; any other change to the file set does.
* **Materialization.** hollow writes the approved files to `<workspace>/<skills_subdir>/<name>/`
  for its harness. The spec wants the path to encode the server identity, wants cached content
  excluded from filesystem-skill discovery paths, and wants immutable or re-verified cached bytes.
  The harness needs a normal skill directory, so the path carries the name only; the
  `SKILL.md` carries the origin banner instead, the cache (`SkillVersionStore`) lives in the
  database and `fetch()` re-verifies the digest on every access, and the directory is per-session
  and rewritten each turn.
* **Identity is `(source, name)`.** The spec keys skills by (server identity, URI). hollow keys by
  source name and skill name; the first entry of a duplicate name in one listing is kept, the rest
  are dropped with a log and an audit record (the spec wants collisions disambiguated and
  surfaced). Same-named skills across sources follow `on_conflict` (use `first` with local sources
  first so a remote skill cannot shadow a local one; `error` refuses the collision loudly).
* **Nested skills** are supporting files only, never activated separately.
* **`"resources": "dynamic"`** skills are declined (the spec allows it).
* `resources/directory/read`, `ttlMs`/`cacheScope` and list-changed notifications are not used.

Operating guide and the `guarded` profile as written in the spec: [`mcp-skills.md`](mcp-skills.md), [`spec/hollow-skill-gating.md`](../spec/hollow-skill-gating.md) section 7.

## Claude Code and `defer`

The Claude adapter returns `permissionDecision: "defer"` from `PreToolUse` for a pending
built-in tool gate (`harness.defer_pending`, default on). Verified live against the installed
Claude Code 2.1.336 through `ClaudeSDKClient` (claude-agent-sdk 0.2.190, streaming mode): the
turn ends with `terminal_reason: "tool_deferred"` and `deferred_tool_use`; a resumed session
re-fires the hook for the deferred call and runs it once granted. With two parallel tool calls
this CLI also ended the turn deferred (one call reported) and re-ran both on resume, so the "defer
is ignored with several calls" fallback was not observed. The fallback is nevertheless safe: the
adapter sets a `can_use_tool` callback that always denies, so a call the hooks did not decide,
including an ignored `defer`, ends as a deny. The adapter drops the client after a deferred turn
and resumes the SDK session on the next one. The SDK's bundled `claude` binary does not run on
this NixOS host (exit 127), so only the nix-provided CLI was exercised.

## Not done

* A launcher for the gateway as its own process (the code has no dependency on a warm harness,
  `StoreSessionResolver` takes plain stores, but there is no entry point or deployment doc).
* `notifications/tasks`, `subscriptions/listen`, MRTR `inputRequests` on tasks.
* `skills` script tools still run in the gateway process, in the session workspace (sandbox
  unchanged); a separate gateway therefore needs the same workspace volume or re-materializes
  skills on demand (it does: `ensure_files`).

## Sources

* SEP-2567 https://modelcontextprotocol.io/seps/2567-sessionless-mcp and the 2026-07-28 changelog
* SEP-2663 https://modelcontextprotocol.io/seps/2663-tasks-extension
* SEP-2848 https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2848, as merged into
  ext-auth PR #43 (`out-of-band-approval.mdx`)
* SEP-2643 https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2643, as ext-auth PR #43
  (`actionable-denials.mdx`)
* SEP-2640 https://modelcontextprotocol.io/seps/2640-skills-extension
* RFC 8785 JSON Canonicalization Scheme
