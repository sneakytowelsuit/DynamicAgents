# hollow

A **hollow agent**: one entry point with only global sensibilities. For each request it builds
an agent from [Agent Skills](https://agentskills.io/specification). Every skill can require
**gates**, which are named predicates. Gates can deny or halt a request, or ask a human to approve
it, and some approvals may take days. Loading a skill unlocks tools. Every tool call goes through
an MCP gateway that enforces those permissions, attaches the right identity and writes an audit
record.

The core doesn't depend on any particular harness or model provider. The Claude Agent SDK is the
first harness adapter. Skill routing uses TypeSafe **Jev**, with Haiku as a fallback.

```
React chat (OIDC/PKCE) ─▶ control plane (FastAPI, SSE, approvals, audit) ─▶ runtime (/invocations)
                                   │  Postgres (sessions, events, approvals, outbox, audit)      │
                                   │  outbox ─▶ (optional) Temporal workflows                     ├─▶ harness (Claude Agent SDK)
Keycloak (users, roles, token exchange)                                                       └─▶ MCP gateway ─▶ tickets (demo)
```

## Highlights

* **Gates per skill.** Gates are declared in `SKILL.md` `metadata` and stay spec-compliant. A
  failed gate denies the skill, halts the request, or asks for approval. Gates fail closed, and
  their errors are RFC 9457 problem details.
* **Role-based access per gate.** Job levels and functional roles. Each gate has its own approver
  policy, and self-approval is off by default.
* **Approvals:**
  * approvals belong to a session and survive restarts;
  * a resume always returns to the platform's own session ID;
  * a rejected request can be asked for again, with a cooldown and a cap;
  * a grant can take effect later;
  * an approver can choose to decide later;
  * an approver can approve a user's requests in advance for a set time.
* **Privacy.** Approvers see an agent-written summary that the requester reviews first, never the
  prompt itself.
* **Identity modes per MCP tool:**
  * `user`: on-behalf-of token exchange;
  * `agent_for_user`: the agent's token plus a hollow-signed actor attestation;
  * `agent`: the agent's own identity.

  Every call is audited.
* **Routing** predicts which skills a request needs, before the main model runs. Jev answered 91.9%
  of the labelled cases exactly, with a median of 39 ms. Haiku is the fallback. Bad backend
  configuration shows up on `/healthz`.

## Run it

**Nix (development).** Requires `direnv` and `nix-direnv`:

```sh
direnv allow                 # dev shell: Python 3.13 + uv, Node 22, Keycloak, Postgres, Temporal, Podman
nix run .#dev                # Postgres, Keycloak, tickets, API and web via process-compose
hollow --user alice          # or the REPL
```

**Containers (no Nix).** See [`docs/docker.md`](docs/docker.md) for credentials (API key,
`claude setup-token`, or a mounted login):

```sh
docker compose -f compose.yaml -f compose.phase3a.yaml --profile phase3a up --build
# + HOLLOW_ORCHESTRATOR=temporal ... --profile temporal   to use Temporal
```

Open http://localhost:5173. The demo users are listed in
[`docs/dev-stack.md`](docs/dev-stack.md); every password is `password`.

## Docs

| | |
|---|---|
| [`DESIGN.md`](DESIGN.md) | Architecture, request lifecycle, contracts, RBAC, RFC 9457, resumability |
| [`docs/phase3-gateway-identity.md`](docs/phase3-gateway-identity.md) | MCP gateway, identity modes, audit |
| [`docs/identity.md`](docs/identity.md) | Token exchange, delegation findings, inspecting tokens |
| [`docs/mcp-skills.md`](docs/mcp-skills.md) | Skills delivered over MCP (SEP-2640): trust modes, reviews, the demo skills server |
| [`docs/approvals-v2.md`](docs/approvals-v2.md) | Re-request, scheduling, standing approvals, private summaries |
| [`docs/temporal.md`](docs/temporal.md) | Optional Temporal orchestration behind the transactional outbox |
| [`docs/dev-stack.md`](docs/dev-stack.md) / [`docs/docker.md`](docs/docker.md) | Running the stack with Nix or containers |

## Tests

```sh
uv run pytest -q             # 445 tests; Postgres and Temporal tests use throwaway local servers
pnpm -C web test             # web unit tests
uv run python scripts/router_eval.py --help   # labelled routing eval (live backends)
```
