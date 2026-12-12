# Wave 4: durable notifications, skills over MCP, per-tool gating

Layer: reference implementation (durable notifications are demonstration). The spec is in [`spec/`](../spec/).

These are the decisions the user made on 2026-12-10. This file is the build spec. The shared
contracts already exist on branch `wave4`:

* `core/types.py`: `Stage.TOOL`, `ToolCall`, `GateContext.tool`, `GateSpec.scope`, the new
  `Approval` fields (`kind`, `tool`, `args_digest`, `consumed_at`), `ApprovalStore.consume`,
  `Notification`/`NotificationStore`, and `TrustMode`/`CapabilityFingerprint`/`SkillVersion`/
  `SkillVersionStore`.
* `core/config.py`: the `SourceConfig` fields for `type: mcp`, `McpServerConfig.tool_gates`,
  and `HollowConfig.tool_gates`.
* `migrations/0004_approvals_tools.sql`, plus the store changes for both approval stores
  (`tests/store/test_approvals_tools_stores.py`).

Reserved migration numbers: `0005_notifications.sql` (§1) and `0006_skill_versions.sql` (§2).

## 1. Durable notifications

**Today.** Reminders are timed correctly, but the notification only exists in
`ControlPlane._notes`, which is in memory. `due_reminders()` clears the database row once the
reminder is handed over, so a restart loses it. A standalone Temporal worker cannot deliver a
reminder at all. The "waiting for the user" retry hint (`Host._waiting`) is also in memory only.

**Build:**

* A `notifications` table behind `NotificationStore`, with a memory and a Postgres
  implementation in `store/notifications.py`. `dedupe_key` is UNIQUE, so delivering twice
  changes nothing.
* `deliver_due_reminders(now, approvals)` claims the due reminder rows and inserts the
  notifications **in one transaction** (`FOR UPDATE SKIP LOCKED`). Any process can call it: the
  outbox sweeper, the API, or a standalone Temporal worker (the activity receives the stores, not a
  callback into the API). Remove the "embedded worker only" caveat from the code and from
  `docs/temporal.md`.
* Push: Postgres `NOTIFY hollow_notifications, '<recipient>'` on insert. The API holds one
  `LISTEN` connection, the same pattern as the session events, and fans out to
  `GET /api/notifications/stream` (SSE, scoped to the caller, `Last-Event-ID` supported). The
  memory store uses an asyncio fan-out.
* API: `GET /api/notifications?unread=1`, `POST /api/notifications/read {ids?}` (marks them
  read, never deletes), and keep `DELETE /api/notifications` working as "mark all read".
* **Resolution.** When an approval is decided, expires or is superseded, its open notifications
  get `resolved_at` (`resolve(approval_id=…)`). Resolved notifications are hidden by default.
* **Wait for the user.** `Host._on_wait_for_user` writes a `waiting_for_user` notification
  (recipient = session owner, `session_id`, `data.calls = [tool names]`, dedupe
  `wait:<session>:<tool>`). The host's next turn that carries a user token reads the
  unresolved ones for that session, adds the retry hint, and resolves them. The owner sees
  "session X needs you" in the bell, and the hint survives restarts. (Built: if the same tool
  waits again after the earlier notification was resolved, the host adds a new one with a
  `:<epoch-ms>` suffix on the dedupe key, since the plain key is taken for good.)
* **Role recipients** (built after the first cut). `Notification.recipient` is a subject or
  `role:<name>`. A principal's recipient set is `{subject} | {"role:" + r for r in
  hierarchy.expand(roles)}` (`core/rbac.recipients_of`), so `role:admin` reaches every admin and
  `role:manager` every manager and above. The `NotificationStore` contract takes the viewer and
  that set: `list(viewer, recipients, ...)`, `mark_read(viewer, recipients, ids, at=)`,
  `subscribe(recipients)`. **Read state is per viewer** for every notification, kept in
  `notification_reads (notification_id, subject, read_at)` (migration `0008`, which backfills
  from the old `read_at` column; the column is no longer written or read), and `read_at` in a
  returned Notification is this viewer's. Marking read never affects another viewer, a non-member
  of the recipient never sees or marks the row, and a role notification is pushed to every live
  subscriber whose set contains it. `resolve(approval_id=...)` is global. The first user is
  `skill_update` (section 2): opening a review notifies each role of its reviewers policy.
* Web: the bell subscribes to the stream, shows unread notifications, marks them read, and
  deep-links to the approval or session.

## 2. Skills delivered over MCP (consume only)

The convention is **SEP-2640**, the MCP skills extension
(https://modelcontextprotocol.io/seps/2640-skills-extension):
skill files are resources at `skill://<skill>/<path>`, alongside `skills/list` and
`skills/get` (the frontmatter plus a file manifest with per-file sha256). The published
`mcp==2.3.0` has no helpers for it, so implement the client side against the SEP text, read
from the page itself. If a server does not advertise the extension, fall back to
`resources/list` and filter for `skill://`.

* **`sources/mcp.py`: `McpSkillSource`** implements `SkillSource`. It is configured as
  `skills: [{type: mcp, server: <mcp_servers name>, trust, reviewers, allowed_servers,
  refresh_s}]`. It connects with the gateway's connector and the credential broker, using the
  **agent** identity: listing skills involves no user, and every fetch is audited.
  * `list_skills()` returns level-1 manifests only (they feed routing).
  * `fetch()` runs only after the load gates pass, and verifies each file's sha256 against
    the manifest. On a mismatch it fails closed.
  * The bundle digest uses the same algorithm as local skills (`SkillManifest.digest`), so
    approvals stay pinned to the exact files.
* **Policy cannot get weaker.** `allowed-tools` and `hollow-mcp` entries naming a server
  outside `allowed_servers` are dropped, and the drop is logged. `trust: instructions` strips
  every script.
* **Capability fingerprint** (`CapabilityFingerprint`): allowed tools, MCP servers, required
  gates, on-deny, tool gates, and scripts as (path, sha256).

**Update rules per trust mode** (default `strict`, SEP-2640; the other three are opt-in
deviations, see `docs/mcp-skills.md` "Deviations"):

| Mode | First sight | Text-only change | Capability change |
|---|---|---|---|
| `strict` | **hold** | **hold** | **hold** |
| `guarded` | text only: apply; else hold | apply | **hold** |
| `trusted` | apply, unless it grants `allowed-tools` or servers | apply | apply, unless it widens the grant |
| `instructions` | as `guarded`, after stripping scripts, `allowed-tools` and servers | apply | as `guarded` |

* **`strict` revokes.** SEP-2640: a different file set or digest "MUST" make the host "treat the
  prior approval as revoked and re-prompt before loading or executing". So when a changed version
  is held, the previously approved version becomes `revoked` and **the skill is not served at all**
  until a reviewer approves the new version. A revoked version offered again is held again
  (a new review). A rejected one is never offered again.
* The other modes keep **stale-while-review** (`guarded`, `trusted`, `instructions`): the last
  approved version keeps serving while a held one waits. In `guarded` mode, removing a gate,
  widening `allowed-tools`, adding a server, and adding or **changing** a script are all
  fingerprint changes.
* **Stale-while-review.** Every version seen is cached by content in `SkillVersionStore`
  (`store/skill_versions.py`, memory and Postgres, migrations `0006` and `0010`). The routing
  listing and `fetch()` serve the current *approved* version. Under `strict` the first version ever
  seen is held too; under `guarded` a text-only first version is approved automatically and one
  that has scripts or tools is **held** until a reviewer approves it.
* **A review is an approval** with `kind="skill_update"`,
  `session_id = SKILL_UPDATE_SESSION_PREFIX + source`, `skill`, `gate="skill-update"`,
  `skill_digest = <new digest>`, `approvers = SourceConfig.reviewers.to_policy()` (**admin
  only by default**; delegating to a per-source role is purely a config change), and
  `summary` = a readable capability diff ("adds tool X; script Y changed"). It appears in the
  normal approver inbox.
  * Granting it marks the version approved and makes it the new baseline.
  * Rejecting it marks it rejected; that digest is never re-offered.
  * **No session is resumed** for this kind: guard every resume and continuation path on
    `kind`.
* User approvals already pin `skill_digest`, so an approval granted against the old version
  does not carry over to the new one. This is existing behaviour; keep it.
* **Demo:** `src/hollow_demo/skills_server/` serves two skills over SEP-2640 (one text-only, one
  with a script tool), read from a directory so an E2E test can publish v2 by editing files.
  Add it to process-compose, `compose.phase3a.yaml` and `hollow.yaml`.
* Signing (trusting a publisher's key instead of a source) is out of scope, but leave a seam
  for it.

**As built** (details and SEP conformance notes in [`docs/mcp-skills.md`](mcp-skills.md)):

* Refresh is lazy (the first `list_skills()` after `refresh_s`), not a background task.
* A new or changed skill's files are fetched and verified at refresh time (needed for the bundle
  digest and the fingerprint) and cached; `fetch()` serves the cached approved bundle after the load
  gates and makes no request.
* `guarded`/`instructions` hold on any fingerprint difference, including removing a tool or script;
  `strict` holds on any difference of the file set at all. A first version is "text only" when it has no scripts, allowed tools, servers or per-tool gates.
* A decision on a review is applied by `hollow.host.stores.decide_and_enqueue` (no outbox row);
  the source also reconciles decided reviews from the approval store on every refresh.
* `SkillVersionStore` gained `list_versions(source, skill=None)`.

## 3. Per-tool gating

* **`Stage.TOOL`.** A gate predicate sees `GateContext.tool = ToolCall(name, args,
  args_digest, server)`.
* **Declaration (union).** A skill can add gates; it never removes the operator's:
  * by the operator: `mcp_servers[].tool_gates` (glob over the bare tool name) and
    `tool_gates` (globs over harness built-ins such as `Bash`);
  * by the skill: `metadata.hollow-tool-requires: "<tool>=<gate>[,<gate>] ..."`, parsed into
    `SkillManifest.tool_requires`.
* **One engine, two enforcement points:**
  * the gateway's `_on_call_tool`, after `ledger.permits` and before the credential broker
    (this covers MCP tools and skill-script tools);
  * the Claude SDK `PreToolUse` hook, for harness built-ins.

  Both call one `GateEngine` method, and the result is an RFC 9457 problem like every other
  gate result.
* **Approval scope is chosen by the gate** (`GateSpec.scope`, default `"call"`):
  * `call`: the approval key includes `tool` and `args_digest`. It is consumed
    (`ApprovalStore.consume`) immediately before the downstream call, so it is used exactly
    once, and a concurrent duplicate fails closed. A retry with *different* arguments needs a
    new approval.
  * `tool`: the key includes `tool` only. Any arguments are allowed until the grant expires.
  * Standing approvals, re-requests, scheduled grants, deadlines and reminders all apply
    unchanged.
* **Privacy.** Approvers never see the raw arguments, except fields the operator declares in
  `approver_fields` (shown verbatim; docs/approvals-v2.md section 4). The summarizer describes the intended
  call from the tool name and arguments, with the same rules as for prompts, and the requester
  reviews it and releases it. The approval view shows the tool name and the scope.
* **Pending and resume.** A pending tool gate ends the turn the same way a pending load gate
  does. On grant, the continuation tells the model to retry *that* tool call (with the same
  arguments, for `call` scope).
* **Audit.** A tool-stage decision is written to the audit log, including denials and pending
  results.
* **Demo change.** `ticket-admin` loads freely and `mcp__tickets__whoami` is free;
  `close_stale_tickets` requires `bulk_close_approved` (scope `call`), declared in `hollow.yaml`
  under `mcp_servers.tickets.tool_gates`.

### Built (notes where behaviour is more specific than the text above)

* A `call` grant is consumed by the enforcement point right before the downstream call (gateway:
  after the credential lookup; hook: at the allow), not inside evaluation. See
  `docs/phase3-gateway-identity.md`.
* Pending tool calls are audited as outcome `pending` with an `approval-required` problem
  (migration `0007_audit_pending.sql` widens the audit CHECK).
* The `PreToolUse` hook only judges harness built-ins; `mcp__*` tools are gated at the gateway.
* The server for skill-script tools is `skills` (`mcp__skills__<skill>__<script>`); operator
  `tool_gates` globs match their full name.
* `Summarizer.summarize` gains optional `tool` / `tool_args` keywords (passed only for tool
  approvals); the args come from the owner-only `approval_requested` event, not from the approval row (which since
  migration 0010 holds the full arguments of a `call` grant for call binding, and never shows them to
  approvers).
* `Decision.consume` (tuple of grant ids) and `GateEngine.consume()` were added to the contract.
