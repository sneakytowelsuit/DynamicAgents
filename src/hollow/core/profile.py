"""Harness profile: everything core needs to know about how ONE harness names and uses tools.

Core is harness-neutral. A harness adapter supplies a `HarnessProfile`; the ledger, the gate
engine, the gateway and the host receive the pieces they need from it instead of hard-coding
Claude Code's conventions (tool names, the `mcp__<server>__<tool>` prefix, the `Skill` tool).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

#: tool input -> the "primary argument" a pattern like `Bash(git:*)` is matched against.
ArgExtractor = Callable[[Mapping[str, Any]], str | None]


def first_of(*keys: str) -> ArgExtractor:
    """Extractor: the first of `keys` that holds a string in the tool input."""

    def extract(tool_input: Mapping[str, Any]) -> str | None:
        for k in keys:
            v = tool_input.get(k)
            if isinstance(v, str):
                return v
        return None

    return extract


@dataclass(frozen=True)
class ToolNaming:
    """How a harness spells an MCP tool: a format with `{server}` and `{tool}` placeholders
    (Claude Code: `mcp__{server}__{tool}`). Skills reference MCP tools in `allowed-tools` with
    this spelling, so it is also the name the capability ledger and tool gates see."""

    mcp_format: str

    def __post_init__(self) -> None:
        if "{server}" not in self.mcp_format or "{tool}" not in self.mcp_format:
            raise ValueError("mcp_format needs {server} and {tool} placeholders")

    def full(self, server: str, tool: str) -> str:
        return self.mcp_format.format(server=server, tool=tool)

    def server_prefix(self, server: str) -> str:
        """Everything before the tool part for `server` (for stripping or glob building)."""
        return self.mcp_format.format(server=server, tool="").rstrip()

    def tool_glob(self, server: str) -> str:
        return self.full(server, "*")

    def bare(self, server: str, full: str) -> str:
        """The tool part of `full` for `server` (`full` unchanged when it does not match)."""
        prefix = self.server_prefix(server)
        if full.startswith(prefix) and self.full(server, "") == prefix:
            return full[len(prefix) :]
        return full

    def split(self, full: str) -> tuple[str, str] | None:
        """(server, tool) of an MCP tool's full name, None for other tools."""
        pat = re.escape(self.mcp_format).replace(r"\{server\}", "(?P<server>.+?)")
        pat = pat.replace(r"\{tool\}", "(?P<tool>.+)")
        m = re.fullmatch(pat, full)
        return (m.group("server"), m.group("tool")) if m else None

    def is_mcp(self, full: str) -> bool:
        return self.split(full) is not None


@dataclass(frozen=True)
class HarnessProfile:
    """The adapter-supplied naming and tool profile."""

    name: str
    naming: ToolNaming
    #: tools every session may use before any skill loads.
    base_tools: tuple[str, ...] = ()
    #: tool name -> primary-argument extractor, for `Tool(arg-pattern)` ledger patterns.
    extractors: Mapping[str, ArgExtractor] = field(default_factory=dict)
    #: the harness' native "load a skill" tool (None when it has none: the gateway
    #: `load_skill` tool is then the only way).
    skill_tool: str | None = None
