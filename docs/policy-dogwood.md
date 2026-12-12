# Policy gates: Dogwood policies over the event history

Layer: reference implementation (the demo policies are demonstration). The spec is in [`spec/`](../spec/).

hollow has a gate type that evaluates a [Dogwood](https://github.com/dogwood-policy/dogwood) policy.
Dogwood is an open, strict superset of Cedar (`permit` / `forbid`, forbid wins, empty policy
denies) whose rules can look at what happened before: `when temporal { ... }` and
`unless temporal { ... }` with `formerly`, `previous`, `since`, `count` and `sum`, each bounded by
a `within` window. That is what "at most 3 ticket closes a day", "no egress after a secret was
read" and "publish only after a passing test run" need and a stateless PDP cannot say.

Operators declare the gates in `hollow.yaml`; they work everywhere a Python gate name does
(`hollow-requires`, `hollow-tool-requires`, `tool_gates`, `skill_gates`, `preconditions`). Code:
`src/hollow/policy/dogwood.py` (the gate), `src/hollow/policy/history.py` (what is recorded),
`src/hollow/store/history.py` (the store), migration `0014_history.sql`. Demo policies:
`demo/policies/*.dw`. Install: `pip install 'hollow[dogwood]'` (`dogwood-aws==1.2.0`, exact pin,
and cedarpy; both are in the dev group).

The reference interpreter is documented as not meant for production, and it leaves timestamp
integrity, event provenance, durability and audit to the host. This page is mostly about what
hollow does for those four.

## Config

```yaml
history:                       # what is recorded (section: "Event history")
  record_fields:               # globs over full tool names -> argument fields kept on events
    mcp__tickets__close_stale_tickets: [older_than_days:long]
    mcp__skills__release_notes__run_tests: [suite]
  tags:                        # derived by hollow from the real arguments
    secret: { tool: Read, field: file_path, glob: ["**/.env", "**/secrets/**"] }
    egress: { tools: [WebFetch, WebSearch, "mcp__web__*"] }
  max_window: 24h              # Dogwood max_window: longest `within` a policy may use
  max_horizon: 24h             # nested windows add up to at most this; also how long events are kept
  max_replay_events: 5000      # more than this inside the horizon fails the gate closed
  enabled: null                # null: on when any dogwood gate exists; true/false forces it

dogwood_gates:
  close_quota:
    policy: demo/policies/close_quota.dw   # relative to the working directory, like skills.path
    scope: principal           # principal | session: whose history the policy sees
    on_deny: ask               # deny (default) | ask | halt
    approvers: { min_level: manager }      # ask mode; a policy annotation can narrow it
    approval_scope: call       # TOOL stage, ask mode: call (one exact call, once) | tool
    requestable_by_default: false          # see "Approvable denials"
  no_exfil:
    policy: demo/policies/no_exfil.dw
    scope: session
    on_deny: halt

tool_gates:                    # built-ins and skill scripts (globs over full names)
  WebFetch: [no_exfil]
mcp_servers:
  - name: tickets
    tool_gates: { close_stale_tickets: [close_quota] }   # MCP tools: per server, bare names
```

Everything is checked at start-up and a mistake refuses to start: an unreadable or invalid `.dw`
file (`dogwood.validate`), a `within` longer than `max_window`, nested windows over
`max_horizon`, an unknown annotation value, a gate name that clashes with an `authzen` or Python
gate. Names a gate lists must be registered, as for every gate.

`scope` is *whose history*; `approval_scope` is the existing `GateSpec.scope` (what a grant
covers). They are two different questions, hence two keys.

## Policies

A policy is a `.dw` file in the `Hollow` namespace. Actions are tools:

* `Hollow::Action::"<id>"` where `<id>` is the harness' full tool name with every character
  outside `[A-Za-z0-9_]` replaced by `_` (`mcp__tickets__close_stale_tickets`, `Read`,
  `mcp__web_search__go` for `mcp__web-search__go`). Dogwood's schema generator only takes
  identifiers; two names that differ only in such characters share an action.
* Principal `Hollow::User::"<subject>"`, resource `Hollow::Gateway::"hollow"`.
* `context.input` holds the call's declared fields (`record_fields`; optional), `call_key` (the
  arguments digest) and one Bool `tag_<name>` per declared tag, always present. A response also
  has `context.output.status` (0). Unconstrained rules (`action` with no `==`) also reach Dogwood's
  base actions, which have no `input`: write `context has input && ...` in them.
* The action schema is generated with `dogwood.mcp_to_cedar_schema` from a manifest hollow builds
  from the config and the actions in play. hollow's own actions: `approval`, `skill_load`,
  `skill_route`, `precondition`, `tag`.

```cedar
@id("close_quota")
@hollow_remediation("approval")
@hollow_approvers("manager")
forbid (principal, action == Hollow::Action::"mcp__tickets__close_stale_tickets", resource)
when temporal {
    exists (n: Long). ((count for (t: Timepoint). where (
        formerly within 24h (Hollow::Action::"mcp__tickets__close_stale_tickets"::request{} && tp(t))
    )) == n && n >= 4)
}
unless temporal {
    !Hollow::Action::"mcp__tickets__close_stale_tickets"::response{} since within 1h
    Hollow::Action::"approval"::response{ input.call_key: context.input.call_key,
                                          input.gate: "close_quota" }
};
```

Dogwood facts worth knowing here: the default event schema pins `callerPrincipal`, so temporal
operators already look at one principal's events; `formerly` and `count` include the current
timepoint (the request being decided counts, hence `n >= 4` for "at most 3"); a window is
inclusive; predicates match values, not globs (that is what tags are for).

## Event history

Append-only table `history_events` (`hollow.store.history`, memory and Postgres, one test suite
over both). One row per fact:

| column | content |
| --- | --- |
| `ordinal` | assigned by the store (`bigserial`); replay order |
| `ts` | the SERVER clock when hollow writes the row. Never a value from a caller. Replay clamps it to non-decreasing |
| `session_id`, `principal`, `harness`, `agent` | from the authenticated `RequestContext` (`trusted.subject` first, as the AuthZEN gate), the harness profile name, `trusted.agent`. Never from arguments or client hints |
| `gate` | request rows only: the gate that decided it. Request rows are private to their gate |
| `action`, `tool`, `server` | full tool name, bare tool, MCP server (NULL for built-ins) |
| `kind`, `status` | `request` (allowed / denied), `response` (ok), `error` (error) |
| `call_key` | args digest of the call (JCS, sha256) |
| `fields` | ONLY the operator-declared projections (`record_fields`), typed and capped at 512 chars. A value that does not fit its declared type is left out |
| `tags` | derived tags |
| `dedupe_key` | makes a write idempotent (approvals) |

**Where events are written.**

* Gateway tool-call path (`Gateway._run_call`, `_run_skill_tool`): a `request` row right before
  the downstream call, then a `response` (tool ran, not an error result) or `error` (downstream
  exception, error result, failing skill script). `load_skill` writes a `skill_load` response.
* Claude adapter, harness built-ins: the `PreToolUse` hook writes the `request` row after the gates
  allowed the call; new `PostToolUse` / `PostToolUseFailure` hooks write the `response` / `error`.
  They are registered only when history is on. MCP tools are not recorded here (the gateway does
  it); the `Skill` tool is recorded when it loads.
* Dogwood gates write the `request` row themselves (below), so a call judged by one is not written
  a second time by the enforcement point.
* Approvals: a grant is written when it is decided (`host.stores.decide_and_enqueue`, with the
  deciding principal's level and rank from the RBAC hierarchy) and, for a grant that takes
  effect later, when a Dogwood gate first presents it (level `unknown`, rank -1, which no
  comparison accepts). Dedupe key `approval:<id>`, so never twice.

**Transactions.** The existing audit write is a separate, best-effort call on its own connection,
so there is no audit transaction to join; hollow does not restructure it. What is atomic: a Dogwood
gate's read-replay-decide-append runs inside one `HistoryStore.section` (one Postgres
transaction under the advisory lock). The `response` / `error` row is a second write after the
tool ran; if it fails the failure is logged loudly (`history write failed`) and the call is not
undone, which means later decisions under-count. That is the one place the history can be behind
reality; the audit log remains the record of truth for what ran.

**Retention.** Rows older than `max_horizon` cannot change any decision (Dogwood bounds how far
back a policy looks) and are deleted, at most once a minute per process, when a recorder writes.
`HistoryRecorder.prune()` does it on demand.

**What is deliberately not stored:** arguments other than declared fields, tool output, free
text, client hints, the prompt.

### Tags

`history.tags` rules run on the real arguments at record time. `tools` are globs over full names;
with `field` + `glob` the argument must be a string matching a path glob (`**` crosses
directories, `**/.env` also matches `.env`; the path is normalised first, so `a/../.env` is
tagged). A tag is stamped on the call's events and exposed two ways: `context.input.tag_<name>`
on the request being decided, and, because Dogwood predicates cannot glob, as a marker event
`Hollow::Action::"tag"::response{ input.tag: "<name>", input.tool: ... }` replayed right after
the tagged call's successful `response`. "A secret was read" is therefore a fact about a read that
happened, not one that was merely attempted.

### Denied attempts

A request hollow allowed is replayed as a Dogwood `request`; a request it denied is replayed as an
`error` event of the same action. So a refused attempt is never counted as an attempt that went
ahead, and never satisfies a `response` precondition. A policy that chains on `error` events (for
example "no failed test run since the last passing one") sees denied attempts of that action as
failures too.

A `request` row means "this policy let it through", written when the decision is made. Counting
requests (as `close_quota` does) therefore counts calls that are running or done, which is what
makes a cap safe under concurrency; a call that a LATER gate refuses, or that fails downstream,
still counts. Count `response` events instead for "successful" semantics, and accept that
parallel calls can overrun by the number in flight.

## Evaluation and locking

For each evaluation the gate:

1. takes `HistoryStore.section(gate, scope key)`: Postgres runs `pg_advisory_xact_lock(
   hashtext(gate), hashtext(scope key))` on one connection inside one transaction; memory holds an
   asyncio lock per key. Scope key: the principal, or principal + session;
2. if the engine handed it a granted approval, appends the `approval` event (idempotent);
3. reads the scope's events inside `max_horizon` for this gate (non-request rows, its own request
   rows, request rows no gate wrote), refusing to go on past `max_replay_events`;
4. in a worker thread builds a fresh `DogwoodAuthorizer` (policy, generated schema, event schema
   with `max_window`/`max_horizon`), feeds the history, then the current request as the decision
   event (timestamp: server clock, `system.now` set from it);
5. appends the request row with the verdict (`allowed` / `denied`) in the same section.

Because the verdict is stored with the row inside the lock, N concurrent calls see each other's
decisions: ten parallel closes under a cap of three give exactly three allows (tested on Postgres
and memory). The row is written with the verdict rather than before it because rows are never
updated; the lock makes the difference invisible. Cross-process safety is the Postgres lock;
memory's lock is per process, as the memory store is.

Fresh authorizer per call costs about 3 ms for a few events; the loop is not blocked and the
engine's `gate_timeout_s` applies.

## Deny plus remediation

The engine stays two-valued, allow or deny, and hollow never overrides a deny. PENDING is hollow's
enforcement-point behaviour for a deny that has a remedy (as with SEP-2848, SEP-2643 and ARAP),
not a third decision.

**Which policies decided.** `DogwoodAuthorizer.is_authorized` returns `determining_rules`, the
indexes of the policies in file order (the same numbering as the `policy_<k>__temporal_<j>`
names in the lowered Cedar). At start-up hollow lowers the file with `dogwood.lower`, reads each
policy's annotations from the Cedar with `cedarpy.policies_to_json_str` and checks the count
against `dogwood.check_parse`; `Rule` objects (id, effect, annotations) are indexed the same way.
A deny with no determining rule is the default deny (no permit matched).

### Annotations

| annotation | on | meaning |
| --- | --- | --- |
| `@id("...")` | any | the rule id in problem extensions and logs (default `policy<k>`) |
| `@hollow_remediation("approval")` | forbid | a denial this forbid causes can be lifted by an approval. The only value today; others refuse to start. Without it the forbid is hard |
| `@hollow_approvers("manager")` | forbid with a remediation | who may approve: a bare word is the lowest job level, `role:<name>` a functional role, comma separated (`"director, role:release-manager"`); a principal qualifies with any role OR the level, as in gate config. Replaces the gate's `approvers` |
| `@hollow_reason("...")` | any | operator text shown to the model as the reason (200 characters, one line). Default: `message` from config, else a fixed sentence |

**Approvable.** A deny is approvable only if EVERY determining forbid carries
`@hollow_remediation("approval")`. One forbid without it makes the deny hard, even with
`on_deny: ask`. The default deny (no permit) is approvable only with
`requestable_by_default: true`. With several determining forbids the approvers are merged to
never be weaker than any: the highest `min_level`; roles only when all that name roles agree; role
sets that conflict with no level fall back to the top level. A re-evaluated denial (a grant was
presented and the policy still said no) is final, never approvable again.

`on_deny: deny` and `halt` ignore remediation (the denial is just a denial); `halt` ends the
request.

### A grant is an input, never a bypass

`GateSpec.reevaluate` is set for dogwood gates, so (as for AuthZEN gates) a granted approval does
not satisfy the gate by itself:

1. the approver grants; hollow records the `approval` event with the server clock;
2. the model retries; the engine finds the granted, unused, unexpired approval and hands it to the
   gate (`GateContext.approval`); the gate appends the event if it is not there yet and evaluates
   afresh;
3. the policy's own `unless temporal { ... Hollow::Action::"approval"::response{ ... } }` decides
   whether the approval suffices. Pin `input.call_key: context.input.call_key` to bind it to the
   exact call; `input.gate`, `input.tool`, `input.scope` (`call` / `tool`) and
   `output.decided_by`, `output.decided_by_level`, `output.decided_by_rank` are there to match;
4. `scope: call` grants are consumed only if the fresh evaluation allows (`Decision.consume`), so
   a denial leaves them unused.

To make an approval single use at the policy level too, end the chain on the thing it permitted:
`!<tool>::response{} since within 1h approval::response{...}` (as `close_quota.dw`), which stops
holding once the approved call has completed. Approved calls are recorded like any other and count
towards later caps. Standing approvals do not auto-grant dogwood gates (they would skip the
re-evaluation).

## Failing closed

An evaluator exception (`DogwoodError`, a Cedar evaluation error in `decision.errors`, a history
store failure, a window over `max_replay_events`, a missing history store) raises out of the gate.
The engine logs the cause and shows hollow's fixed wording, `gate '<name>' failed (system
problem)`, never the raw text; a timeout says `timed out (system problem)`. A broken gate cannot
be bypassed by asking: the engine drops `ask` for it. A Cedar evaluation error would otherwise
make a policy silently not apply, so it is treated as a failure, not as an allow.

A replayed event that Dogwood rejects (does not conform to the schema) raises as well, rather than
being skipped, because skipping a `response` would make caps under-count. Stored values are
re-coerced to the CURRENT declared types on replay, so changing `record_fields` does not poison
old rows; fields that are no longer declared are dropped.

## Trust model

| input | source | who controls it |
| --- | --- | --- |
| timestamp, ordinal | hollow's clock and the database | server only |
| principal, session, agent, harness | authenticated `RequestContext`, `trusted`, the harness profile | server only; `Policy.client_hints` is never read (tested) |
| declared fields | the call's arguments, projected | the model/caller, but only the operator-declared names, typed, capped |
| tags | operator rules over the arguments | the operator's rule; a model can only trigger it by really calling the tool on the path |
| approval facts | the approval row and the deciding principal's roles | server only |
| `call_key` | digest of the arguments | derived |

The policy text itself is operator config read at start-up. Remaining gaps, stated plainly:
tool arguments are model-chosen, so a policy that keys on a free-text field can be dodged by
rewording (match tags and structured fields instead); the history is only as complete as the
enforcement points that write it (a tool that bypasses hollow's gateway and hooks leaves no event);
the `response` write is best effort (see Transactions); `dogwood-aws` is the reference
interpreter, pinned to an exact version.

## What the model sees

The same as every gate: a one-line reason (the annotation text, `message`, or a fixed sentence)
through `problems.model_reason`, the problem `type`, and for a pending denial the approval wording.
Problem extensions carry `policy` (the gate) and `rules` (rule ids) for the UI and events; policy
source, history rows and event fields never reach the model.

## Demo

`demo/policies/` and `hollow.yaml`:

* `close_quota.dw` (gate `close_quota`, scope principal, ask, manager): at most 3 allowed
  `close_stale_tickets` per principal per 24 h, then an approvable denial lifted by a manager's
  approval for that exact call. **Declared and validated but not attached**, because attaching it
  to `close_stale_tickets` would count the demo flows' closes across runs and eventually ask bob for
  approvals. To try it add `close_quota` to `mcp_servers[tickets].tool_gates.close_stale_tickets`.
* `no_exfil.dw` (gate `no_exfil`, scope session, halt): after a successful `Read` of `.env`,
  `.env.*` or a `secrets/` path, every egress-tagged tool is blocked for the session. Hard: no
  annotation. Attached to `WebFetch` and `WebSearch` (not unlocked by any demo skill).
* `release_after_tests.dw` (gate `release_after_tests`, scope session, deny): the release-notes
  skill gained two demo tools, `run_tests` (simulated; `failures` > 0 exits 1) and `publish_notes`
  (prints only). Publishing needs a passing `run_tests` in the session within 1 h, and a later
  failing run takes it back. `format_notes` is untouched, so the existing release-notes flow is
  unchanged.

Try it: ask the agent for release notes and to publish them; it is refused until it runs the
tests. Unit tests run the same policies: `tests/policy_dogwood/`.

## Writing an adapter

A harness adapter records through `hollow.policy.history.HistoryRecorder`
(`host.history`; adapters get it through `bind_history(recorder)` when they define it):
`record_request(ctx, call)` after the gates allowed a built-in call and only when
`has_dogwood_gate(engine.registry, decision.outcomes)` is false, then `record_result(ctx, call,
ok=...)` when it finished, and `record_skill_load(ctx, skill)` when a skill loads. Build `ToolCall`
with the harness' full tool name; set `HarnessProfile.name` (it becomes `harness`).

The Codex adapter (`BuiltinGuard`) is the reference for a harness that has an approval callback
instead of hooks: it records the `request` when it answers `accept` and the `response` / `error`
on `item/completed` (see docs/harness-codex.md, "Event history").

## Not done

* A `request` row is not written in the audit transaction (separate, existing write path).
* Only the `approval` remediation exists.
* Gate scope `tool` approvals have no `call_key` to pin (they are not bound to arguments).
* `previous`-style chains over denied attempts see them as `error` events (see Denied attempts).
* No UI for the history.
