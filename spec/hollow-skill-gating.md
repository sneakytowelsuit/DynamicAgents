# Hollow skill gating

Status: Draft, personal proposal, not affiliated with the MCP or Agent Skills projects.

This document specifies the parts of hollow that no existing standard covers: how an Agent Skill
declares gates, when its tools become available, how an operator adds to those declarations, and
how remote skills may be updated. Everything else is delegated to the standards listed in
[README.md](README.md). The key words MUST, MUST NOT, SHOULD and MAY are used as in RFC 2119.

Each section says either "this spec defines" or "this spec uses X as defined in Y". Where hollow
extends another standard, the text says "hollow extension".

## 1. Scope

This spec defines:

* three `metadata` keys that declare gates in a `SKILL.md` (section 3);
* a stricter profile of `allowed-tools`, "unavailable until loaded" (section 4);
* the operator overlay that adds gates to skills (section 5);
* an optional update profile for remote skills, `guarded` (section 7).

This spec uses, without redefining them: Agent Skills ([specification](https://agentskills.io/specification)),
MCP tool calls and sessionless MCP ([SEP-2567](https://modelcontextprotocol.io/seps/2567-sessionless-mcp)),
skills over MCP ([SEP-2640](https://modelcontextprotocol.io/seps/2640-skills-extension)), tasks
([SEP-2663](https://modelcontextprotocol.io/seps/2663-tasks-extension)), out-of-band approval
([SEP-2848](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2848)), actionable
denials ([SEP-2643](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2643)),
[AuthZEN 1.0](https://openid.net/specs/authorization-api-1_0.html) with the COAZ-MCP binding and
the Access Request and Approval Profile (ARAP), [Dogwood](https://github.com/dogwood-policy/dogwood),
[RFC 8785](https://www.rfc-editor.org/rfc/rfc8785) (JCS), [RFC 8693](https://www.rfc-editor.org/rfc/rfc8693)
(`act` claim) and [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) (problem details).

It does not specify: identity brokering, approver UIs, notification, approval scheduling,
orchestration, routing, or any policy language.

## 2. Terminology

* **Gate**: a named predicate that returns allow or deny for a request. How a gate is implemented
  is not specified. A gate MAY be a function, an AuthZEN PDP query or a Dogwood policy.
* **Enforcement point (EP)**: code outside the model that evaluates gates and blocks the action.
  An MCP gateway is one; a harness pre-tool hook is another.
* **Stages**: `LOAD` (a skill is being loaded) and `TOOL` (one tool call is about to run).
* **Load grant**: the record, per session, that a skill passed its LOAD gates (section 4).
* **Operator**: the party who configures the EP. A skill author is not the operator.
* **Remediation**: an action that can turn a deny into an allow, for example a human approval.
  (SEP-2643 term.)

## 3. Metadata keys

This spec defines these keys, all inside the Agent Skills `metadata` map. Agent Skills fixes that
map as string to string, so every value is a string. A file using them stays valid for clients
that do not know them, and such clients ignore them.

| Key | Grammar | Meaning |
|---|---|---|
| `hollow-requires` | space-separated gate names | LOAD gates. The skill loads only if all allow. |
| `hollow-on-deny` | `deny` \| `halt` \| `ask` (case-insensitive) | What a failed LOAD gate does. `deny`: the skill is refused and the request continues. `halt`: the request ends. `ask`: a remediation (approval) is requested. When absent, each gate's own default applies. |
| `hollow-tool-requires` | space-separated `<tool>=<gate>[,<gate>...]` | TOOL gates that apply to calls of `<tool>` (a full tool name or glob) while this skill is the loaded skill granting it. |

Rules:

1. A producer MUST treat an invalid value as a parse problem. An EP MUST NOT treat a skill with an
   unparseable gate declaration as ungated.
2. A gate name that is not registered at the EP MUST deny (fail closed); it MUST NOT be skipped.
3. A skill MAY add gates and MAY make `hollow-on-deny` stricter. It cannot remove or weaken a gate
   the operator applied (section 5).
4. `hollow-triggers` (a routing regex), `hollow-mcp` (names of MCP servers the skill needs) and
   `hollow-origin` (set by the EP on remote skills) are hollow keys outside this spec's normative
   scope. They never grant access.

## 4. Load grants: the `allowed-tools` profile

The Agent Skills `allowed-tools` field (Experimental, a space-separated list of tool patterns)
means "pre-approved while the skill is active" in Claude Code and GitHub Copilot, and Codex ignores
it. **This spec does not redefine the field.** It defines a stricter profile that an EP MAY adopt,
called *unavailable until loaded*:

1. A tool that no base tool entry and no loaded skill's `allowed-tools` pattern names MUST be
   refused at the EP, whatever the model asks for.
2. A tool named by a skill's `allowed-tools` MUST be refused until that skill has a load grant in
   the session.
3. A load grant is created only when the skill's LOAD gates (its own, plus the operator's) all
   allow at the EP. Reading or fetching the skill's files, by any route, MUST NOT create one.
4. A load grant belongs to one session and one skill content digest. It lasts until the session
   ends. If the skill's content digest differs from the digest at grant time, the grant MUST NOT
   apply and the skill MUST be loaded again, which re-runs its LOAD gates.
5. A load grant makes the tool *callable*. It does not make the call *allowed*: TOOL gates
   (section 5) still apply on every call.
6. For an MCP gateway: `tools/list` MUST NOT depend on load grants (SEP-2567, no list that changes
   as a side effect of other requests). A call to a tool whose skill is not loaded MUST return a
   denial whose remediation is "load skill X first" (SEP-2643 envelope, `remediation: available`),
   naming only skills the caller may see.
7. A pattern of the form `Tool(arg-pattern)` limits the grant to calls whose primary argument
   matches. How a harness's primary argument is chosen is harness-specific. Compound shell
   commands MUST be split, and each part MUST match; a redirection MUST NOT pass unless the
   pattern names it.

## 5. Tool-call gating and the operator overlay

TOOL gates for a call are the union of:

* operator gates for that tool (operator configuration);
* operator overlay gates for the skill that grants the tool (below);
* the skill's `hollow-tool-requires` gates.

**Operator overlay** (this spec defines it; hollow's configuration key is `skill_gates`). The
operator MAY attach to a skill name or glob: LOAD gates (`requires`), a floor `on_deny`, and
`tool_requires` in the grammar of section 3. Rules:

1. The overlay is a union with the skill's declarations. A skill MUST NOT remove, replace or
   weaken anything the overlay adds.
2. When several overlay entries match one skill, their gates are unioned and the strictest
   `on_deny` wins, ordered `halt` > `deny` > `ask`.
3. Overlay LOAD gates run with the operator's `on_deny` only. A skill's `hollow-on-deny` governs
   only the gates the skill declares itself, and for those the strictest of skill and operator
   applies. A skill's `hollow-on-deny` has no effect on TOOL gates.
4. Every gate named by the overlay MUST exist when the EP starts. Otherwise the EP MUST refuse to
   start.
5. The overlay is operator configuration and is not part of the skill, so it does not change the
   skill's digest or capability fingerprint.
6. A TOOL gate runs at the EP for the call regardless of which harness issued it. Operator gates
   apply even when no loaded skill is known for the call; skill-declared gates apply only through
   the skill that grants the tool.

## 6. Decisions, remediation and approvals

**Decisions are two-valued.** A gate returns allow or deny. "Pending" is not a third decision: it
means *deny, with a remediation available*, as in SEP-2643 (actionable denials) and SEP-2848
(out-of-band approval). Standard policy engines stay two-valued and are not extended: an AuthZEN
PDP says permit or deny, and a Dogwood policy allows or forbids. Whether a denial can be
remediated by approval is stated by the PDP (ARAP access-request hint) or, for Dogwood, by policy
annotations (hollow extension: `@hollow_remediation("approval")`, `@hollow_approvers(...)`). A
denial with no such statement is final: it MUST NOT open an approval.

**An approval is an input, never a bypass.** For gates backed by a policy engine (AuthZEN,
Dogwood):

1. A granted approval MUST be presented to the engine as an input to a fresh evaluation. The gate
   allows only if the engine now allows.
2. A grant for a final (non-approvable) denial MUST have no effect.
3. State that came from the model or the request body (arguments, client hints) MUST NOT be able
   to claim an approval, or to raise a privilege.
4. For a gate implemented as a native predicate, hollow extension: a granted approval satisfies
   that one gate for the approved key and nothing else. Other gates still run.

**Call binding.** For a call-scoped approval:

1. The approval is bound to the tool, the session, the owner and the full call arguments. The
   binding compares arguments in RFC 8785 canonical form (SEP-2848 call binding). Arguments MUST
   be stored server-side and MUST NOT reach the client; a digest alone MAY be used as a lookup key
   but not as the only comparison.
2. The grant is single use. It MUST be consumed immediately before the call executes, and only if
   the fresh evaluation allows. A failed credential lookup MUST NOT consume it. A duplicate
   concurrent call MUST NOT both run.
3. A different set of arguments needs a new approval.

**Scope (hollow extension).** SEP-2848 forbids standing grants. This spec adds a *tool* scope: a
grant that covers any arguments of one tool for the rest of the session. An EP offering it MUST
mark the gate as tool-scoped, and MUST default every gate to call scope. An operator who needs
strict SEP-2848 behaviour uses call scope only.

**Approvers see what the operator allows.** Approvers MUST NOT see model-written text as evidence
of what a call does. The operator declares which top-level argument fields approvers see verbatim.
The same selection MAY come from the operator's COAZ-MCP mapping (`x-authzen-mapping`). A skill
MUST NOT be able to change this selection.

**Pending calls as tasks.** A pending call is returned as an MCP task, as defined by SEP-2663, when
the request declared the tasks extension. A rejected, expired or cancelled approval completes the
task as not executed (SEP-2848 disposition). Without the extension the call is refused with
`remediation: undisclosed`.

## 7. Remote-skill update policy

Skills fetched over MCP follow SEP-2640. The relevant text is that an approval is bound to the
skill's `resources` set (every `uri` and `digest`), that a changed set revokes the approval and
requires a new prompt, and that `allowed-tools` is ignored for MCP-origin skills unless the user
has approved that grant.

**`strict` (default, conforms).** First sight and every change of the file set are held for review.
While held, the skill is unavailable, including previously approved content. A rejected version
is never offered again.

**`guarded` (optional profile, hollow extension, deviates from SEP-2640).** An EP MAY offer it only
as an explicit operator opt-in. It MUST NOT be the default. It is modelled on browser extension
permission escalation (an update that adds no permission installs silently; one that does is held
for review). It defines:

1. The **capability fingerprint** of a skill is: allowed tools, MCP servers, declared gates
   (`hollow-requires`, `hollow-on-deny`, `hollow-tool-requires`), and every script (path and
   digest). Anything under `scripts/`, any executable-looking file and any file starting with `#!`
   is a script.
2. A new version whose fingerprint is unchanged (text-only) MAY be applied without review.
3. A version whose fingerprint differs in any way, including removing a gate, MUST be held for
   review. While it is held, the last approved version MAY keep serving.
4. First sight is applied only if the skill can act on nothing: no scripts, allowed tools, MCP
   servers or per-tool gates (gates and on-deny only restrict, so they do not count). Otherwise it
   is held.
5. Every grant of `allowed-tools` is still approved by a reviewer, so the SEP-2640 `allowed-tools`
   requirement holds. Content-bound approval does not hold for text-only edits, and stale
   serving is a further deviation. An EP offering `guarded` MUST say so in its documentation.

Both profiles: the approver is a configured reviewer role acting for the deployment, not the end
user (a deviation, see section 10). Policy applied to a remote skill MUST NOT widen what it asks
for: entries naming servers outside an operator allow-list are dropped, and `hooks` frontmatter is
ignored.

## 8. Model-facing denial text

A refusal returned to the model:

1. MUST state that the action was blocked or is waiting, and MUST NOT tell the model to retry
   around the refusal. It SHOULD tell the model to report to the user and not read the skill's
   files as a workaround.
2. MUST NOT name an individual approver or include an approver's comments. It MAY name a role.
3. MUST use hollow's own wording for the reason. Free text from a gate or a PDP MUST be
   sanitised, reduced to one line and capped before it reaches the model. Gate-author extension
   members of a problem document MUST NOT reach the model.
4. MUST use the SEP-2643 disclosure rules for its machine-readable part:
   `remediation: available` only when the client can act (a task, or "load skill X first");
   `undisclosed` when a human decision exists but the client can do nothing; `unavailable` for a
   final denial. A hint type defined here (`hollow.load_skill`) is a hollow extension; clients
   ignore unknown hint types.
5. MAY name at most three suggested alternatives, and only skills the caller may see.
6. The text for a LOAD denial MUST be the same from every enforcement point (the harness hook and
   the gateway).

Problem documents use RFC 9457.

## 9. Security considerations

* **Code, not prompt.** Gates, load grants and TOOL gates are enforced by the EP's code. The model
  is told about them only so it can explain a refusal. A model that ignores the text cannot get
  past the EP. Statements to the model such as "do not work around this" are courtesy, not
  controls.
* **Enforcement must cover every route.** A skill's tools are protected only if every route to the
  tool passes an EP. Where a harness has a path to the tool that bypasses the EP (a shell that can
  read files, a built-in with no hook), the skill's text can be read without a load grant. An EP
  MUST document such routes.
* **Fail closed.** An unreachable PDP, a timeout, an unregistered gate or a gate that raises MUST
  deny, and MUST NOT be approvable.
* **Untrusted inputs.** Request-body hints and tool arguments MUST NOT grant anything. They may
  restrict.
* **Approval fatigue and spoofing.** What approvers see is chosen by the operator (section 6).
  Model-written summaries are labelled as such.
* **Remote skills** are untrusted content. The EP SHOULD mark their origin to the model.
* **`guarded` risk.** A text-only change can alter model behaviour without anyone reading it.
  Operators SHOULD enable it only for servers they run.
* **Not covered.** Prompt injection inside permitted tool results, sandbox escapes by scripts,
  and the compromise of the EP itself.

## 10. Conformance

An implementation conforms to **the base profile** if it meets sections 3, 4, 5, 6 (call scope
only) and 8. It conforms to **the remote profile** if it also meets section 7 `strict`. `guarded`
is separate and optional. Where an implementation deviates, it MUST list the deviation.

The reference implementation (this repository) is tracked in [README.md](README.md#conformance-mapping).
Its known deviations from this spec:

* Section 6, pending as task: no `notifications/tasks`. Cancelling a task does not cancel its
  approval, which stays open until decided or expired.
* Section 6, call binding: pinned objects, delegation chain and implementation digest are not
  stored.
* Section 7: the approver is the source's configured reviewers, not each user. Files are fetched at
  listing time, not on load. The reviewed digest is that of the bundle after policy, not the
  `resources` set.
* Section 4.7 and 9: on the Codex harness there is no hook layer; with `shell: read-only` the
  model can read the text of an unloaded skill. Tool calls through the gateway are enforced
  identically.
* Section 3.1: a malformed `hollow-tool-requires` entry is reported as a parse problem and skipped,
  so that tool has no skill-added gates (the operator's still apply). An invalid `hollow-on-deny`
  value is reported and treated as unset. The skill still parses and loads. The spec requires such
  a skill to be refused or treated as gated; the implementation does not do that yet.
* Section 4: a harness built-in tool is enforced by a pre-tool hook, where a harness has one
  (Claude Code), not by the gateway.
* The implementation also offers `trusted` and `instructions` update modes. They are not part of
  this spec and are less strict than `guarded` in what applies silently.
* Native-predicate gates (section 6.4) are satisfied by an approval without re-running the
  predicate on the grant.

The full list of departures from MCP SEPs is in [../docs/mcp-compliance.md](../docs/mcp-compliance.md).
