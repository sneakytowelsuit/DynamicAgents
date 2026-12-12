# hollow

A **hollow agent** is one entry point with only global sensibilities. For each request it builds
an agent from [Agent Skills](https://agentskills.io/specification). A skill can require **gates**:
named predicates that can deny or halt a request, or ask a human to approve it. Loading a skill
unlocks its tools, and every tool call goes through an enforcement point that checks gates, attaches
identity and writes an audit record.

This repository has three layers. Only the first is the proposal.

| Layer | What it is | Where |
|---|---|---|
| **Spec** | The normative text for what is new: gate declarations in skill metadata, the "unavailable until loaded" profile of `allowed-tools`, the operator overlay, and the remote-skill update policy. It reuses existing standards for everything else. | [`spec/`](spec/) |
| **Reference implementation** | Code that implements the spec and shows it working. | [`src/hollow/`](src/hollow/) |
| **Demonstration** | A complete product-shaped setup around the implementation, to show how the spec can be used. Not part of the spec. | see below |

Status of the spec: draft, personal proposal, not affiliated with the MCP or Agent Skills projects.

## Status and outstanding work

As of 2026-12-12. Verified: about 900 Python tests and 50 web tests pass, and the container stack
(Podman, Postgres, Keycloak, Temporal, Claude model) passes these end-to-end runs:
per-tool gating, strict remote skills, AuthZEN/Cedar rules, durable notifications, and the
client-attribute bypass fix.

Outstanding:

- **Codex adapter is not yet run against a live model.** It is unit-tested, and it has been run
  against the real `codex app-server` 0.167.1 binary with no model attached. A live run needs a
  login to hollow's own Codex home (see [`docs/harness-codex.md`](docs/harness-codex.md)). Known
  gaps versus the Claude adapter are listed there. The main ones: there is no `defer`, so after
  an approval the model has to retry the call; and the shell should stay `off`.
- **The Dogwood deny path is shown by tests only.** Live, the model followed the skill and ran
  the tests before publishing, so only the allow path has been exercised end to end.
- **mise support is verified on Linux only.** It was tested in a Debian container: all tools
  install, the tests and lint pass, and the full dev stack starts. It has not been tested on
  macOS. bubblewrap and Docker/Podman are system packages that mise cannot provide (see
  [`docs/dev-environment-mise.md`](docs/dev-environment-mise.md)).
- **The implementation still differs from the spec in places**, all listed in the spec's
  conformance section ([`spec/hollow-skill-gating.md`](spec/hollow-skill-gating.md)):
  - A malformed `hollow-tool-requires` entry is skipped, rather than the skill failing to load.
  - Plain Python `ask` gates accept a granted approval without re-evaluating. AuthZEN and Dogwood
    gates re-evaluate.
  - Remote skill files are fetched at listing time, not on load.
- **Remote demo skills start out held for review.** That is the `strict` default. Log in as an
  admin (`erin`) and approve `text-stats` and `style-guide` before using them
  ([`docs/mcp-skills.md`](docs/mcp-skills.md)).
- **`tests/router/test_live.py::test_live_jev` needs a valid `TYPESAFE_API_KEY`.** It fails
  without one; deselect it.

## Spec

[`spec/hollow-skill-gating.md`](spec/hollow-skill-gating.md) is the specification.
[`spec/README.md`](spec/README.md) says which concepts are defined by it and which are reused from
MCP SEPs, AuthZEN, Dogwood and RFCs, maps requirements to tests, and notes how it relates to
Strands Box.

## Reference implementation

The pieces that implement the spec, under `src/hollow/`:

| Directory | Role |
|---|---|
| `core/` | Engine: gate registry and evaluation, skill parsing, capability ledger, `load_skill`, tool gating, approvals, RFC 8785 canonicalisation, RFC 9457 problems, config, harness profile |
| `gateway/` | MCP gateway, the enforcement point for any MCP-capable harness: sessionless, tasks, actionable denials, skill-script tools |
| `adapters/` | Harness adapters: `claude_sdk/` (Claude Agent SDK, with a pre-tool hook) and `codex/` (OpenAI Codex app-server) |
| `store/`, `host/` | Stores (memory and Postgres) for sessions, ledgers, approvals, tasks, history, skill versions, and the wiring that builds a host |
| `policy/` | Policy backends: native Python gates, AuthZEN PDP client, Dogwood runtime and event history |
| `sources/` | Skill sources: local and MCP (SEP-2640, with the update policy). Git, S3 and database sources are stubs |

Related docs: [`DESIGN.md`](DESIGN.md), [`docs/mcp-compliance.md`](docs/mcp-compliance.md),
[`docs/policy-authzen.md`](docs/policy-authzen.md), [`docs/policy-dogwood.md`](docs/policy-dogwood.md),
[`docs/harness-codex.md`](docs/harness-codex.md). The full index is [`docs/README.md`](docs/README.md).

## Demonstration

These show how the spec can be used. None of it is part of the spec, and a different deployment
could replace any of it.

* **Web app** (`web/`, React with OIDC/PKCE) and the **control plane** (`src/hollow/server/`:
  FastAPI, SSE, approvals API, audit).
* **Approval workflow extras:** private summaries that the requester releases, snooze and
  reminders, standing approvals, re-request after rejection, scheduled grants
  ([`docs/approvals-v2.md`](docs/approvals-v2.md)).
* **Durable notifications** (bell, role-addressed notes, skill-update reviews).
* **Temporal orchestration** behind the transactional outbox (`src/hollow/orchestration/`,
  [`docs/temporal.md`](docs/temporal.md)).
* **Identity:** a Keycloak realm (`keycloak/`), a credential broker with `user`, `agent_for_user`
  and `agent` modes ([`docs/identity.md`](docs/identity.md)).
* **Routing:** the Jev router with Haiku as a fallback (`src/hollow/router/`). Jev answered 91.9%
  of the labelled cases exactly, with a median of 39 ms.
* **Demo skills** (`skills/`, `demo/remote-skills/`), **demo MCP servers** (tickets, remote
  skills; `src/hollow_demo/`), a **demo PDP** with Cedar policies (`src/hollow_demo/pdp/`) and
  **demo policies** (`demo/policies/`), and example gates (`gates/`).
* **Container stack and dev stack:** `compose*.yaml`, `docker/`, `nix/`, `process-compose.yaml`.

```
React chat (OIDC/PKCE) ─▶ control plane (FastAPI, SSE, approvals, audit) ─▶ runtime (/invocations)
                                   │  Postgres (sessions, events, approvals, outbox, audit)      │
                                   │  outbox ─▶ (optional) Temporal workflows                     ├─▶ harness (Claude Agent SDK or Codex)
Keycloak (users, roles, token exchange)                                                       └─▶ MCP gateway ─▶ tickets (demo)
```

## Features, by layer

The earlier feature list, now labelled. "Spec" items are in `spec/`; the others are not.

**Spec**

* **Gates per skill**, declared in `SKILL.md` `metadata`, so files stay valid Agent Skills. A
  failed gate denies the skill, halts the request, or asks for approval. Gates fail closed.
* **Per-tool gates**, declared by the operator (`hollow.yaml`) or added by a skill. An approval
  covers one exact call (used once) or, as a hollow extension, the tool for the rest of the
  session. Approvers see a summary of the call and any argument fields the operator declared
  (`approver_fields`), never the other arguments.
* **Operator overlay** (`skill_gates`): adds gates to any skill, and a skill cannot remove them.
* **Skills over MCP** (SEP-2640). The default (`strict`) holds first sight and every change for
  review and makes the skill unavailable until approved. `guarded` is an opt-in profile: text-only
  updates apply automatically, and an update that changes what a skill can do (tools, servers,
  gates, scripts) is held while the last approved version keeps serving.

**Reference implementation**

* Errors are RFC 9457 problem details. Resumable sessions. A resume always returns to the
  platform's own session ID.
* Role-based access per gate: job levels and functional roles, a separate approver policy per gate,
  self-approval off by default.
* Identity mode per MCP tool: `user` (on-behalf-of token exchange), `agent_for_user` (the agent's
  token plus a hollow-signed actor attestation), `agent` (the agent's own identity). Every call is
  audited.
* Policy gates through AuthZEN and Dogwood.

**Demonstration**

* Approvals that survive restarts, can be requested again with a cooldown and a cap, can take
  effect later, can be snoozed, and can be given in advance for a set time.
* Privacy: approvers see an agent-written summary that the requester reviews first, never the
  prompt itself.
* Durable notifications: reminders, "session needs you" notes and skill-update reviews, stored in
  Postgres, pushed live and addressable to a role.
* Routing that predicts which skills a request needs before the main model runs, with Jev first
  and Haiku as a fallback. Bad backend configuration shows up on `/healthz`.

## Run it

**Nix (development).** Requires `direnv` and `nix-direnv`:

```sh
direnv allow                 # dev shell: Python 3.13 + uv, Node 22, Keycloak, Postgres, Temporal, Podman
nix run .#dev                # Postgres, Keycloak, tickets, API and web via process-compose
hollow --user alice          # or the REPL
```

**mise instead of Nix.** [`mise`](https://mise.jdx.dev) installs the same toolchain (Python 3.13,
Node 22, Postgres 17, Keycloak, Temporal, ...) from prebuilt binaries on Linux and macOS, and
`mise.toml` carries the same environment and tasks. Nix stays the primary setup; see
[`docs/dev-environment-mise.md`](docs/dev-environment-mise.md) for what mise cannot provide
(bubblewrap, Docker or Podman):

```sh
mise trust && mise install   # tools from mise.toml
mise run setup               # uv sync + pnpm install
mise run dev                 # same stack as `nix run .#dev`;  mise tasks  lists the rest
```

**Containers (no Nix).** See [`docs/docker.md`](docs/docker.md) for credentials (API key,
`claude setup-token`, or a mounted login):

```sh
docker compose -f compose.yaml -f compose.phase3a.yaml --profile phase3a up --build
# + HOLLOW_ORCHESTRATOR=temporal ... --profile temporal   to use Temporal
```

Open http://localhost:5173. The demo users are listed in
[`docs/dev-stack.md`](docs/dev-stack.md); every password is `password`.

## Tests

```sh
uv run pytest -q             # about 900 tests; Postgres and Temporal tests use throwaway local servers
pnpm -C web test             # web unit tests
uv run python scripts/router_eval.py --help   # labelled routing eval (live backends)
```

`uv run pytest -q tests/core/test_repo_config.py` checks that the repository's own `hollow.yaml`
builds a working host.
