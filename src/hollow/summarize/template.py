"""Deterministic fallback summary: no model, never touches the prompt."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def template_summary(*, skill: str | None, gate: str, reason: str, tool: str | None = None) -> str:
    if tool:
        return f"Requests to run tool {tool} (gate {gate}): {reason}"
    what = f"skill {skill}" if skill else "a protected action"
    return f"Requests use of {what} (gate {gate}): {reason}"


class TemplateSummarizer:
    async def summarize(
        self,
        *,
        prompt: str,
        skill: str | None,
        gate: str,
        reason: str,
        tool: str | None = None,
        tool_args: Mapping[str, Any] | None = None,
    ) -> str:
        return template_summary(skill=skill, gate=gate, reason=reason, tool=tool)
