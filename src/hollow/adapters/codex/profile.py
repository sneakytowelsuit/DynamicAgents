"""Codex naming and tool profile.

Naming. Codex exposes an MCP tool as `mcp__<server>__<tool>`, the same spelling Claude Code uses,
so a skill's `allowed-tools`, operator `tool_gates` and the ledger work unchanged with either
harness (this is what lets one hollow.yaml gate both).

Built-ins. Codex's own tools are not named like Claude's. Hollow gates them under the Claude
names so one policy covers both harnesses: Codex's shell is `Bash` (primary argument `command`)
and its patch tool is `Edit` (primary argument `file_path`). Codex has no `Read`/`Glob`/`Grep`
tools and no native skill tool, so there are no harness base tools: the gateway's `load_skill`
is the only way to load a skill.
"""

from __future__ import annotations

from hollow.core.profile import HarnessProfile, ToolNaming, first_of

#: hollow's gate name for Codex's shell tool (`item/commandExecution/requestApproval`)
SHELL_TOOL = "Bash"
#: hollow's gate name for Codex's patch tool (`item/fileChange/requestApproval`)
PATCH_TOOL = "Edit"

CODEX_EXTRACTORS = {
    SHELL_TOOL: first_of("command"),
    PATCH_TOOL: first_of("file_path", "path"),
}

CODEX_PROFILE = HarnessProfile(
    name="codex",
    naming=ToolNaming("mcp__{server}__{tool}"),
    base_tools=(),
    extractors=CODEX_EXTRACTORS,
    skill_tool=None,
)
