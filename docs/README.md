# Docs index

Every file here starts with a `Layer:` line. The layers are:

* **spec**: normative text. It lives in [`../spec/`](../spec/), not in this directory.
* **reference implementation**: how the code in `src/hollow/` implements the spec.
* **demonstration**: how the spec can be used in a product-shaped setup. Not part of the spec.

## Spec

* [`../spec/hollow-skill-gating.md`](../spec/hollow-skill-gating.md): the specification.
* [`../spec/README.md`](../spec/README.md): new versus reused, conformance mapping, relation to Strands Box.

## Reference implementation

| Doc | Contents |
|---|---|
| [`../DESIGN.md`](../DESIGN.md) | Architecture, request lifecycle, contracts, RBAC, RFC 9457, resumability |
| [`mcp-compliance.md`](mcp-compliance.md) | Which MCP SEPs hollow implements, and the one list of deviations (SEP-2567/2575/2663/2848/2643 and SEP-2640) |
| [`mcp-skills.md`](mcp-skills.md) | Skills over MCP (SEP-2640): configuration, trust modes (`strict` default, `guarded`, `trusted`, `instructions`), reviews |
| [`phase3-gateway-identity.md`](phase3-gateway-identity.md) | MCP gateway, per-tool gating, audit |
| [`policy-authzen.md`](policy-authzen.md) | Policy gates that ask an AuthZEN PDP (COAZ-MCP, ARAP) |
| [`policy-dogwood.md`](policy-dogwood.md) | Policy gates over an event history (Dogwood) |
| [`harness-codex.md`](harness-codex.md) | The OpenAI Codex harness: setup, what is enforced where, gaps versus Claude |
| [`wave4.md`](wave4.md) | Per-tool gating, skills over MCP, durable notifications (design and as-built notes) |

## Demonstration

| Doc | Contents |
|---|---|
| [`approvals-v2.md`](approvals-v2.md) | Re-request, scheduling, standing approvals, private summaries, approver-visible fields |
| [`identity.md`](identity.md) | Keycloak token exchange, delegation findings, inspecting tokens, script isolation |
| [`temporal.md`](temporal.md) | Optional Temporal orchestration behind the outbox |
| [`dev-stack.md`](dev-stack.md) | Running the stack with Nix: users, realm, gate matrix |
| [`docker.md`](docker.md) | Running the stack with containers |
| [`dev-environment-mise.md`](dev-environment-mise.md) | The dev environment without Nix: `mise.toml`, tool table, tasks, what mise cannot provide |
