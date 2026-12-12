# Codex harness (OpenAI Codex, `codex app-server`)

Layer: reference implementation. The spec is in [`spec/`](../spec/).

The second harness adapter. It exists to show that hollow's gating does not depend on Claude
Code: the same `hollow.yaml`, the same skills, gates, approvals and ledger work when the model
runs in OpenAI Codex, because enforcement sits in hollow's MCP gateway, which any MCP client can
use. Pinned to `codex-cli 0.167.1` (the adapter warns when the app-server reports another version).

## Setup

1. Install Codex (Nix: it is on PATH here).
2. Pick hollow's Codex home. It holds the login and Codex's own state, separate from your personal
   `~/.codex`, which hollow never reads or writes. Default `.state/codex` (relative to the process
   cwd; in a git worktree set an absolute path), or `HOLLOW_CODEX_HOME` / `harness.codex.home`.
3. Log in to that home with your ChatGPT/Codex subscription:

   ```sh
   CODEX_HOME=/abs/path/.state/codex codex login
   CODEX_HOME=/abs/path/.state/codex codex login status     # prints the status, never the token
   ```

   The login is used only by Codex for the model. It is never sent to hollow's gateway or to any
   downstream MCP server, and hollow never reads `auth.json`.
4. Select the harness and run as usual:

   ```sh
   HOLLOW_HARNESS=codex hollow-server        # or harness.kind: codex in hollow.yaml
   HOLLOW_CODEX_MODEL=<model id>             # optional; unset = Codex's own default
   ```

   `HOLLOW_HARNESS` wins over `harness.kind`. The default stays `claude`.

Config (all optional) lives under `harness.codex` in hollow.yaml; Claude's keys stay at the top of
`harness:` and the two do not interfere:

```yaml
harness:
  kind: claude                # claude | codex
  codex:
    home: /abs/path/.state/codex
    model: null               # or HOLLOW_CODEX_MODEL
    shell: off                # off | read-only (see "Built-in tools")
    turn_timeout_s: 900
    base_instructions: null   # replaces Codex's own system prompt when set (default: kept)
    config: {}                # extra top-level Codex config keys, merged last
```

hollow writes `<codex home>/config.toml` (mode 600, atomic, rewritten only when it changes) the
first time a turn has the gateway URL. It holds the MCP servers and hollow's pinned settings, no
secrets, and is not committed (`.state/` is gitignored).

## How it works

```
hollow turn ─▶ codex app-server (one process per turn, stdio JSON-RPC)
                 │  initialize / initialized
                 │  account/read        (not logged in -> an error event telling you the command)
                 │  skills/list         (any enabled native skill -> refuse to run)
                 │  thread/start | thread/resume {threadId from SessionRecord.harness}
                 │  turn/start          (prompt; context notes prepended)
                 ◀─ item/started|completed, turn/completed, approval requests
                 └─ MCP (streamable HTTP) ─▶ hollow gateway /mcp/<server>
                                              Authorization: Bearer <per-turn capability token>
```

* **Identity.** The capability token (`sub` = session owner, `sid`, `rid`; the same one the Claude
  adapter uses) reaches Codex as the environment variable `HOLLOW_GATEWAY_TOKEN`, named in
  config.toml by `bearer_token_env_var`. It is never written to a file or passed on the command
  line. The gateway resolves the session from the stores and refuses a token whose owner differs.
  Shell children inherit only a core environment, so the token is not visible to commands.
* **Skills load only through the gateway.** The model gets hollow's base prompt and the list of
  visible skills (name and description) as `developerInstructions` and calls `load_skill`
  (MCP server `skills`). The gateway lists all tools, refuses a call whose skill is not loaded with
  the actionable denial, runs the LOAD gates, writes the ledger. See "Native skills".
* **Threads.** The hollow session maps to one Codex thread id stored with
  `SessionStore.set_harness(session, "codex_thread", id)`. Later turns `thread/resume` it. If the
  rollout is gone (a wiped Codex home) the adapter says so, starts a fresh thread and stores the
  new id.
* **State.** Nothing is warm: one app-server process per turn, closed when it ends. The gateway
  serves the session from the stores, so a cold restart changes nothing. While a turn runs, the
  adapter lends the gateway its live turn (user token for `user`-mode credentials, event stream).

### Pending approvals

Codex has no deferral and no MCP tasks, so the flow is the non-deferred one:

1. The gateway refuses the call with the `WAITING FOR APPROVAL ... tell the user and stop` text and
   opens the approval (`approval_requested` event).
2. The model tells the user and ends its turn; `turn/completed` becomes `done`.
3. An approver decides; the host's existing outbox/orchestrator path starts a continuation turn
   (`APPROVAL_DECIDED`). The adapter `thread/resume`s the same thread with the continuation prompt,
   the model retries the call, and the gateway consumes the grant (`call` scope: that exact call,
   once).

A `halted` event (gateway or built-in gate) makes the adapter `turn/interrupt` the turn and end it
as `done(halted=true)`.

### Native skills

The only skill source is hollow. Defence in depth, in order:

* `skills.bundled.enabled=false` (Codex's bundled skills) and the features `plugins`, `apps`,
  `skill_search`, `skill_mcp_dependency_install` are off (generated config and `-c` flags on the
  app-server command line, so editing config.toml cannot undo them).
* The app-server child runs with a private `HOME` (`<codex home>/home`), so `~/.agents/skills` and
  user dotfiles are not scanned, and with a minimal environment. Hollow materializes skills under
  `skills_subdir` (`.claude/skills`), which Codex does not scan (checked against the binary).
  Codex's repo skill root is `.agents/skills`: nothing hollow writes goes there.
* At the start of every turn the adapter calls `skills/list` for the workspace and refuses to run
  when any skill is enabled.

Verified offline against codex-cli 0.167.1 (`tests/adapters/codex/test_real_binary.py`): an empty
`skills/list` with a skill planted in `.claude/skills`.

### Built-in tools

Conservative by default: `shell: off` disables Codex's shell tools (`shell_tool`, `unified_exec`),
and view_image, web search, sub-agents, image generation, browser/computer use, memories and goals
are always off. The sandbox is `read-only` and the approval policy `on-request`, so anything that
still asks (for example `apply_patch`, which has no off switch in 0.167.1) is routed to hollow.

hollow answers app-server requests like this:

| request | answer |
|---|---|
| `item/commandExecution/requestApproval` | `decline` when `shell: off`; else `accept` only if a loaded skill's `Bash(...)` pattern permits the command (a `bash -lc '...'` wrapper is unwrapped first) **and** the operator/skill TOOL-stage gates for `Bash` allow it (`GateEngine.evaluate_tool`, a `call` grant is consumed); a pending gate opens the approval and declines |
| `item/fileChange/requestApproval` | same, per changed path, under the name `Edit`; paths outside the session workspace are declined |
| `item/permissions/requestApproval`, `item/tool/requestUserInput`, `item/tool/call`, legacy `execCommandApproval` / `applyPatchApproval` | declined / empty |
| `mcpServer/elicitation/request` | accepted only for Codex's own "may I call this tool" prompt on a gateway server (the gateway is the enforcement point); declined otherwise |
| anything else | JSON-RPC `-32601` |

Built-ins are gated under their Claude names (`Bash` for the shell, `Edit` for patches), so
`tool_gates: {Bash: [...]}`, `skill_gates` and skills' `allowed-tools: Bash(echo:*)` apply to both
harnesses unchanged. A decline carries a system `text` event with the reason, and `gate` /
`approval_requested` events as for Claude.

A secondary PreToolUse hook (Codex hooks) was not added: app-server approvals already cover the
built-ins and hooks are advisory.

**`shell: read-only` caveat.** Commands the sandbox allows (reads) do not trigger an approval, so
hollow cannot intercept them. A model with a shell can therefore `cat` a not-yet-loaded skill's
`SKILL.md` from the workspace: the load gate protects the skill's *tools*, not the confidentiality
of its text. The Claude adapter blocks this in its hook. Keep `shell: off` unless the skills are
not secret.

## Profile

`hollow.adapters.codex.profile.CODEX_PROFILE`: name `codex`, `ToolNaming("mcp__{server}__{tool}")`
(Codex's MCP spelling equals Claude Code's, so skills' `allowed-tools` and operator gates are
shared), no base tools (Codex has no Read/Glob/Grep), no native skill tool (`skill_tool=None`:
`load_skill` is the only way), extractors for `Bash` (`command`) and `Edit` (`file_path`).

## Protocol pieces (generated from the pinned binary)

`codex app-server generate-json-schema` / `generate-ts`: client requests `initialize`,
`account/read`, `skills/list`, `thread/start`, `thread/resume` (`excludeTurns`), `turn/start`,
`turn/interrupt`; notification `initialized`; server notifications `item/started`,
`item/completed` (agentMessage -> `text`; mcpToolCall / commandExecution / fileChange ->
`tool_use` + `tool_result`), `turn/completed` (-> `done`; `failed` -> `error` once), `error`
(`willRetry: true` is ignored), `mcpServer/startupStatus/updated` (failed -> a system `text`),
`thread/tokenUsage/updated` (-> `done.usage`); server requests listed above. Wire: JSON lines,
JSON-RPC 2.0 without the `jsonrpc` member.

## Tests

* `tests/adapters/codex/`: unit and flow tests with a scripted app-server (`fake_server.py`) that
  plays the model and calls the **real** gateway over ASGI with the token the adapter gave it:
  event mapping, `load_skill`, NOT LOADED refusal, pending gate -> turn ends -> grant -> resume with
  the same thread id, built-in approvals, native-skills guard, login error, no auth material in
  logs/events/config, config generation, protocol peer, selector.
* `test_real_binary.py`: the real `codex app-server` (no login, no model) connects to the real
  gateway over HTTP with the capability token, lists its tools and calls them via
  `mcpServer/tool/call`. Skipped when `codex` is not on PATH.
* `test_live.py`: the model-driven demo flow; needs the login:

  ```sh
  HOLLOW_CODEX_LIVE=1 HOLLOW_CODEX_HOME=/abs/path/.state/codex \
      uv run pytest -q tests/adapters/codex/test_live.py -s
  ```

## Event history (Dogwood)

When the event history is on (`history.enabled`, or any `dogwood_gates`), the Codex built-ins write
it like Claude's: `BuiltinGuard` records a `request` once the gates accepted the command (action
`Bash`, the unwrapped `command`) or file change (action `Edit`, one call per path), unless a
Dogwood gate judged it and wrote its own row. The matching `item/completed` writes a `response`
(`completed`, exit code 0) or an `error`. A declined request leaves no row, as on the Claude path
(a Dogwood gate records its own denial). Items hollow did not accept, and MCP tool calls (the
gateway records those), are never recorded by the adapter. `record_fields` and `tags` apply to the
names `Bash` / `Edit`; a path glob on `Bash` matches the whole `command` string.

## Known gaps vs the Claude adapter

* No pending `defer`: a pending gate ends the turn and the continuation is a new turn (the model
  must retry the call), instead of resuming the held call.
* No hook layer for built-ins and none for MCP calls (the gateway is the only MCP enforcement
  point; same for Claude).
* `shell: read-only` can read unloaded skill text (see above); Claude's hook blocks that.
* No file confinement of reads: Codex has no Read/Glob/Grep tools, reads go through the shell.
* `apply_patch` cannot be removed, only gated/sandboxed (read-only sandbox + approval answers).
* The skill list is in `developerInstructions`, not Codex's native skill mechanism, and
  `baseInstructions` stay Codex's own unless you set `harness.codex.base_instructions`.
* One app-server process per turn: ~1s startup per turn and no warm client.
* Usage is Codex's token usage, no cost figure.
* Codex's approval prompt for MCP tools (`mcpServer/elicitation/request`) is recognised by
  `_meta.codex_approval_kind == "mcp_tool_call"`; the config sets
  `default_tools_approval_mode = "approve"` so it should not appear. The live flow has not been
  exercised yet (needs the login).
* The REPL (`hollow`) assumes the Claude adapter.
