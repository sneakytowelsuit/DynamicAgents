# hollow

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
