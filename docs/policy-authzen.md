# Policy gates: asking an AuthZEN PDP

Layer: reference implementation (the demo PDP is demonstration). The spec is in [`spec/`](../spec/).

hollow has a built-in gate type that asks an [OpenID AuthZEN](https://openid.net/specs/authorization-api-1_0.html)
policy decision point (PDP). Operators declare the gates in `hollow.yaml`; they work everywhere a
Python gate name does (`hollow-requires`, `hollow-tool-requires`, `tool_gates`, `skill_gates`,
`preconditions`). Code: `src/hollow/policy/`. Demo PDP: `src/hollow_demo/pdp/` with Cedar policies in
`demo/policies/`.

| Spec | Status | What hollow takes from it |
|---|---|---|
| AuthZEN Authorization API 1.0 (Final, 2026-01-12) | followed | Access Evaluation, Access Evaluations (batch), PDP metadata discovery |
| COAZ-MCP binding (Draft 1, 2026-02-13) | followed, with deviations | default `tools/call` mapping, `x-authzen-mapping`, `$` expressions, `evaluation`/`evaluations` envelopes |
| AuthZEN Access Request and Approval Profile, ARAP (WG draft, 2026-06-15) | followed for the PEP side, hollow is the approval service | requestable denial, approval as input to re-evaluation, re-evaluation denials |

## Config

```yaml
policy:
  pdps:
    cedar-demo:
      url: http://localhost:8302        # the PDP identifier; env HOLLOW_PDP_CEDAR_DEMO_URL overrides
      timeout_s: 2                      # whole request, fails closed
      discovery: false                  # true: read /.well-known/authzen-configuration
      bearer_env: null                  # env var NAME with the bearer token hollow presents
      approval_key_env: HOLLOW_PDP_APPROVAL_KEY   # env var NAME, secret shared with the PDP

authzen_gates:
  ticket_policy:
    pdp: cedar-demo                     # must be a policy.pdps key (unknown names fail at load)
    on_deny: ask                        # deny (default) | ask | halt
    approvers: { min_level: manager }   # ask mode; default rbac.default_approvers
    scope: call                         # TOOL stage, ask mode: call (one exact call, once) | tool
    requestable_by_default: false       # only for a PDP that never says (see "Approvable denials")
    subject_attributes: []              # trusted_attributes keys sent as subject properties
    client_hints: false                 # send UNTRUSTED client hints as context.client_hints

mcp_servers:
  - name: tickets
    tool_gates: { close_stale_tickets: [ticket_policy, bulk_close_approved] }
    authzen_mappings:                   # glob over bare tool names; first match wins
      close_stale_tickets:
        approvers_see_mapped_args: true # optional, see below
        x-authzen-mapping:
          evaluation:
            action: { name: close_stale_tickets }
            resource: { type: ticket_queue, id: all-open }
            context: { older_than_days: $params.arguments.older_than_days }

authzen_mappings: {}                    # same shape for built-ins/gateway-local tools (full names)
```

The gate names are plain gate names. `skill_gates: {"prod-*": {requires: [ticket_policy]}}`, a
skill's `hollow-tool-requires: "mcp__tickets__close_stale_tickets=ticket_policy"` and
`preconditions: [ticket_policy]` all work.

## What is sent (request mapping)

Everything comes from hollow's trusted context. Nothing the client typed becomes a subject
attribute.

| AuthZEN | Content |
|---|---|
| `subject` | `{type: user, id: <trusted subject>, properties: {roles: <expanded by the RBAC hierarchy>, level}}` plus the `trusted_attributes` keys listed in `subject_attributes`. From `RequestContext.trusted`, else the authenticated principal. |
| `action` | Default: TOOL stage `tools/call` (COAZ-MCP) with `properties: {stage, tool}`; LOAD `skills/load`; ROUTE `skills/route`; preconditions `hollow/precondition`. A mapping can set `action.name`. |
| `resource` | Default TOOL: `{type: tool, id: <bare tool name>, properties: {full_name, server, skill, skill_source, skill_digest}}`. LOAD/ROUTE: `{type: skill, id, properties: {source, digest}}`. Preconditions: `{type: agent, id: hollow-agent}`. |
| `context` | The mapped fields, plus hollow-owned `session_id`, `stage`, `agent`, and (re-evaluation only) `approval`. A mapping cannot set the hollow-owned names. `client_hints` only when the gate has `client_hints: true`. |

Tool arguments reach the PDP only if the operator's mapping reads them. Undeclared arguments never
leave hollow. **Client hints** are caller-supplied and untrusted; they are off by default, and when
on they appear only under `context.client_hints`. A policy must never grant on them, only restrict.

### `x-authzen-mapping` (COAZ-MCP)

The mapping value is the COAZ `x-authzen-mapping`: exactly one of `evaluation` or `evaluations`.
A string starting with `$` is an expression over `params` (`name` bare tool name, `full_name`,
`server`, `arguments`) and `token` (`sub`, `roles`, `level` and the validated IdP claims on the
principal). `$$x` is the literal `$x`. Plain paths work with no extra dependency:
`$params.arguments.id`, `$params.arguments['customer-id']`, `$params.arguments.tags[0]`,
`$params.arguments.?maybe` (optional: member omitted when absent). Anything else (conditionals,
arithmetic) is CEL and needs `pip install 'hollow[policy]'` (cel-python); without it such a mapping
is rejected when the config loads. A missing required member is a mapping error: the call is denied
with a short hollow sentence and the PDP is not asked. `evaluations` (several decisions for one
call) uses the Evaluations API; if the PDP lacks it hollow sends one Evaluation per entry, as
COAZ-MCP allows. Every decision must permit.

One declaration drives two things. `approvers_see_mapped_args: true` adds the top-level arguments
the mapping reads to what approvers see (`GateEngine.approver_field_sources`), on top of
`approver_fields`, which keeps working unchanged. It is opt in because what the PDP needs and what
an approver should read are different questions; the mapping is operator config, so the operator
decides. For CEL expressions the argument list is a best-effort scan.

## What comes back (response mapping)

* `decision: true` -> allow.
* `decision: false` -> deny. The reason is taken only from user-facing members: `context.reason_user`
  (a string, or a status-keyed object as in the spec's example) or `access_request.display.description`;
  otherwise from fixed hollow wording for the machine-readable `context.reason` codes. It is collapsed
  to one line and capped at 200 characters (`problems.model_reason`), so it becomes the Problem
  `detail` like any other gate reason. Other context members (`reason_admin`, `debug`, ...) are never
  shown. Extensions `pdp`, `reason_code`, `evaluation_id` (validated tokens only) go to the UI and
  events, not the model.
* PDP unreachable, timeout, HTTP error, non-JSON, no boolean `decision`: fail closed with hollow's
  fixed "failed (system problem)" / "timed out (system problem)" wording. The cause is logged, never
  put in the denial. Redirects are not followed.

## Approvable denials and approval as an input (ARAP)

The PDP decision stays two-valued. A denial is either final or requestable. `PENDING` is hollow's
enforcement-point behaviour for a requestable denial, not a third decision.

1. **Which denials are approvable** comes from the PDP: `decision: false` with a live
   `context.access_request` (ARAP; `expires_at` required and in the future). Only when the PDP says
   nothing does config decide (`requestable_by_default`). No hint, no request: a plain denial.
   With `on_deny: ask` a requestable denial opens a hollow approval for the gate's `approvers`; with
   `deny` or `halt` it is just a denial.
2. **The grant is not a bypass.** Python gates treat a granted approval as satisfying the gate. An
   authzen gate does not: the engine hands the granted, unused, unexpired approval to the gate
   (`GateContext.approval`, `GateSpec.reevaluate`) and the gate asks the PDP again with
   `context.approval`:

   ```json
   {"id": "<hollow approval id>", "approved_until": "<RFC 3339>", "decided_by": "meg",
    "requested_by": "bob", "scope": "call", "approver_min_level": "manager",
    "approver_roles": [], "state": "<HS256 JWT>"}
   ```
   `decided_by`, `scope` and the approver policy are hollow server data, never client input.
   `state` (when `approval_key_env` is set) is a JWT signed with a secret shared with the PDP; it
   carries those facts and a hash of the exact request (minus the approval), so the PDP can verify
   them and an approval cannot be moved to another call. The PDP decides whether the approval
   suffices; it may still deny.
3. **Consumed only on allow.** For `scope: call` the grant is claimed only if the fresh evaluation
   allows (`Decision.consume`); a denial leaves it unused. If the PDP denies after approval, the
   gate denies; a re-evaluation denial follows ARAP `next_action`/`reason` (`request` only with a
   new `access_request`, `retry` marks the problem retryable, `none` is final).
4. Standing approvals do not auto-grant authzen gates (they would skip the re-evaluation).

Demo policies (`demo/policies/tickets.cedar`) show both kinds: a **soft** rule (anyone may close
tickets of 30+ days; fewer needs a manager, or a verified `call`-scope approval from a manager-level
approver) and a **hard** rule (`forbid` when `older_than_days < 1`: no approval lifts it, and the
denial is not requestable).

## Try it

`nix run .#dev` starts the `pdp` process (port 8302) and the api waits for it; compose: the `pdp`
service in `compose.phase3a.yaml` (profile `phase3a`). In the demo `close_stale_tickets` runs
`ticket_policy` first, then the existing `bulk_close_approved`:

* bob, 30 days or more: the PDP allows, the existing manager approval gate follows as before.
* bob, 7 days: PDP denial with an access request -> hollow approval for a manager -> after the grant
  the PDP is asked again and allows -> then `bulk_close_approved`.
* anyone, 0 days: denied, no approval offered.

Manually: `curl -s localhost:8302/access/v1/evaluation -d '{"subject":{"type":"user","id":"bob","properties":{"roles":["user"]}},"action":{"name":"close_stale_tickets"},"resource":{"type":"ticket_queue","id":"q"},"context":{"older_than_days":3}}' -H 'content-type: application/json'`.
Edit `demo/policies/*.cedar`; policies are re-read on every request. The demo PDP needs `cedarpy`
(`hollow[cedar]`); tests that use it skip without it. With the PDP down, the tool is denied.

## OPA instead of Cedar

Point `policy.pdps.<name>.url` at any AuthZEN-speaking OPA front. OPA itself does not speak AuthZEN;
third-party shims exist (for example an OPA plugin or proxy that exposes `/access/v1/evaluation`
and maps the request to `input`). Write the Rego against hollow's request: `input.subject.properties.roles`,
`input.action.name`, `input.resource.id`, `input.context.<mapped field>`, and return `{"decision": bool,
"context": {...}}` (put `access_request` in the context for a requestable denial). I did not ship a working
OPA example: it needs a shim that is not in nixpkgs, so this is a pointer only.

## Where hollow deviates

* **Mappings are operator-authored.** COAZ-MCP lets a server declare `x-authzen-mapping` in
  `tools/list`; hollow ignores that (the mapping would be written by the party being authorized) and
  reads mappings only from `hollow.yaml`, per tool. COAZ's trust-anchored subject becomes: the subject is
  always built from trusted context, a mapping may only restate `subject.id: $token.sub`, and cannot add
  subject properties.
* `token` is hollow's trusted view of the principal, not a raw access token. CEL is optional
  (`hollow[policy]`); COAZ says a conforming PEP must have a CEL evaluator.
* Default actions for load/route/precondition are hollow's own (`skills/load`, ...). COAZ only defines MCP methods.
* `permit_on_first_permit` is rejected in mappings (one entry could permit the call).
* **ARAP:** hollow is the access request service. It does not submit to `access_request.endpoint`,
  poll a task handle, or follow any URL from the denial; the approver decides in hollow. It carries the approval in
  `context.approval` with hollow-specific facts beside the standard members, and its own signed
  `state` format. `binding_token`, `evaluation_id` echo and `template` are not forwarded to an
  external service. `approved_at` is not sent (the store has no decision time). `out_of_scope` /
  `approval_expired` do not auto-open a second request while the old grant is still valid.
* Discovery additionally requires advertised endpoints to share the configured origin. TLS is
  recommended, not enforced (the demo is plain http).
* The `X-Request-ID` header carries hollow's request id; a different echoed value fails closed.
