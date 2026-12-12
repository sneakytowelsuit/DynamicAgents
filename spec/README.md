# hollow spec

Status: Draft, personal proposal, not affiliated with the MCP or Agent Skills projects.

The normative text is [hollow-skill-gating.md](hollow-skill-gating.md). It is short on purpose:
it specifies only what no existing standard covers and points to the standards for the rest.
The code in `src/` is a reference implementation of it, and the web app, demo servers and
orchestration are a demonstration of how it can be used. See the [top-level README](../README.md)
for the three layers.

## What is new and what is reused

"Defined here" means the spec text is normative for it. "Reused from" means the spec only
references the standard. "Hollow extension of" means hollow adds to a standard and marks it so.

| Concept | Status | Source |
|---|---|---|
| Gate declarations in `metadata` (`hollow-requires`, `hollow-on-deny`, `hollow-tool-requires`) | Defined here | Carried in the free-form `metadata` map of [Agent Skills](https://agentskills.io/specification), which has no policy field. Proposals for permissions, signing and human-in-the-loop ([#249](https://github.com/agentskills/agentskills/issues/249), [#358](https://github.com/agentskills/agentskills/issues/358), [#247](https://github.com/agentskills/agentskills/issues/247), [#413](https://github.com/agentskills/agentskills/issues/413)) were not adopted. |
| "Unavailable until loaded" profile of `allowed-tools`, with load-grant lifetime | Defined here | Does not redefine `allowed-tools`, which is Experimental and may be replaced ([#144](https://github.com/agentskills/agentskills/issues/144)). Elsewhere it means pre-approval (Claude Code, Copilot) or is ignored (Codex). |
| Operator overlay (`skill_gates`): union, no weakening, strictest `on_deny` | Defined here | None found. |
| Capability-unchanged auto-update of remote skills (`guarded`) | Defined here as an optional profile, deviating | From [SEP-2640](https://modelcontextprotocol.io/seps/2640-skills-extension), whose content-bound approval requirement it relaxes. Precedent: browser extension permission escalation. |
| Remote skill update default (`strict`) | Reused | SEP-2640 |
| Skills over MCP: listing, files, digests | Reused | SEP-2640 |
| Sessionless MCP: unconditional tool list, "load skill X first" error | Reused | [SEP-2567](https://modelcontextprotocol.io/seps/2567-sessionless-mcp) |
| Decisions are allow/deny; "pending" is deny plus an available remediation | Reused | [SEP-2848](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2848), [SEP-2643](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2643), the AuthZEN Access Request and Approval Profile (ARAP) |
| Approval is an input to a fresh evaluation, never a bypass | Reused (stated here as a requirement on gates) | ARAP, [Dogwood](https://github.com/dogwood-policy/dogwood) |
| Approvability marked in Cedar/Dogwood policy (`@hollow_remediation`, `@hollow_approvers`) | Hollow extension of | Dogwood annotations |
| Pending calls as tasks | Reused | [SEP-2663](https://modelcontextprotocol.io/seps/2663-tasks-extension) |
| Call-scope approval bound to full arguments, RFC 8785 form | Reused | SEP-2848, [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785) |
| Tool-scope (session) grants | Hollow extension of | SEP-2848, which forbids standing grants |
| Which arguments approvers see (operator-chosen) | Defined here; may reuse `x-authzen-mapping` | COAZ-MCP binding |
| Actionable denial envelope and disclosure rules | Reused | SEP-2643 |
| Hint type `hollow.load_skill` | Hollow extension of | SEP-2643 |
| Policy engine interface | Reused | [AuthZEN 1.0](https://openid.net/specs/authorization-api-1_0.html), COAZ-MCP |
| History-aware policy | Reused | Dogwood |
| Delegated identity (`act` claim) | Reused | [RFC 8693](https://www.rfc-editor.org/rfc/rfc8693) |
| Error documents | Reused | [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) |
| Tool-scope grants, `guarded` and the denial-text rules at the model | Defined here | See the spec, sections 6, 7, 8 |

## Conformance mapping

Test files in `tests/` that demonstrate each normative section. A test file is evidence, not a
formal conformance suite.

| Spec section | Requirement | Tests |
|---|---|---|
| 3 Metadata keys | Grammar, invalid values, fail closed on unregistered gate | `tests/core/test_skills.py`, `tests/core/test_gates.py`, `tests/core/test_gates_v2.py` |
| 4 Load grants | Unavailable until loaded; load creates grant; changed digest must load again; reading files is not a load; list independent of grants | `tests/core/test_loading.py`, `tests/core/test_ledger.py`, `tests/gateway/test_stateless.py`, `tests/mcp_skills/test_strict.py` (`test_reading_skill_md_is_not_a_load`), `tests/adapters/test_hooks.py` |
| 5 Tool gating, overlay | Union, no weakening, strictest `on_deny`, unknown gate refuses to start | `tests/core/test_skill_gate_overlay.py`, `tests/core/test_tool_gates.py`, `tests/gateway/test_tool_gates.py`, `tests/core/test_repo_config.py`, `tests/adapters/test_hooks_tool_gates.py` |
| 6 Decisions, remediation | Pending is deny plus remediation; grant is an input; forged approval refused; hard forbid not lifted | `tests/policy/test_authzen_gate.py`, `tests/policy_dogwood/test_dogwood.py`, `tests/core/test_gates_v2.py` |
| 6 Call binding | Full arguments, JCS form, single use, mismatch refused, failed credential lookup does not consume | `tests/core/test_jcs.py`, `tests/gateway/test_tool_gates.py`, `tests/gateway/test_tasks.py`, `tests/store/test_approvals_tools_stores.py` |
| 6 Approver view | Operator-declared fields only | `tests/server/test_tool_approvals.py`, `tests/policy/test_authzen_gate.py` (mapping tests) |
| 6 Tasks | Task for pending calls, claim, cancel, owner-only | `tests/gateway/test_tasks.py` |
| 7 Remote skills, `strict` | Default, hold on first sight, revoke on any change | `tests/mcp_skills/test_strict.py`, `tests/mcp_skills/test_source.py`, `tests/mcp_skills/test_sep_client.py` |
| 7 Remote skills, `guarded` | Text-only applies, capability change held, stale serving | `tests/mcp_skills/test_strict.py` (`test_opt_in_guarded_keeps_the_old_behaviour`), `tests/mcp_skills/test_source.py`, `tests/mcp_skills/test_review_api.py` |
| 8 Denial text | Wording, sanitising, envelope never names approvers, same text from hook and gateway | `tests/core/test_gate_text.py`, `tests/core/test_problems.py`, `tests/gateway/test_stateless.py`, `tests/adapters/test_hook_problems.py` |
| 9 Security | Fail closed, untrusted client hints | `tests/server/test_client_hints.py`, `tests/policy/test_authzen_gate.py`, `tests/gateway/test_sandbox.py` |

Known departures of the reference implementation are in section 10 of the spec and in
[docs/mcp-compliance.md](../docs/mcp-compliance.md).

## Relationship to Strands Box

Strands Box is an OS-level sandbox with allow/deny rules only: it decides whether a process may
touch a resource, and has no notion of skills, remediation or approvals. Hollow decides at the
tool-call layer, with identity, history and human approval. They are complementary: a sandbox
bounds what code can do after a call is allowed, and hollow decides whether the call is allowed.
Hollow interoperates through Dogwood, which both can use as a policy language over an event
history. Hollow does not depend on Box.
