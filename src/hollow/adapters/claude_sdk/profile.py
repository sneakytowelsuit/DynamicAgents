"""Claude Code's naming and tool profile (the values core used to hard-code)."""

from __future__ import annotations

from hollow.core.profile import HarnessProfile, ToolNaming, first_of

CLAUDE_EXTRACTORS = {
    "Bash": first_of("command"),
    "Read": first_of("file_path", "path"),
    "Write": first_of("file_path", "path"),
    "Edit": first_of("file_path", "path"),
    "MultiEdit": first_of("file_path", "path"),
    "NotebookEdit": first_of("notebook_path", "file_path"),
    "Glob": first_of("pattern", "path"),
    "Grep": first_of("pattern", "path"),
    "LS": first_of("path"),
    "WebFetch": first_of("url"),
}

CLAUDE_PROFILE = HarnessProfile(
    name="claude_sdk",
    naming=ToolNaming("mcp__{server}__{tool}"),
    base_tools=("Skill", "Read", "Glob", "Grep"),
    extractors=CLAUDE_EXTRACTORS,
    skill_tool="Skill",
)
