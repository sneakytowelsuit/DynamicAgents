"""Deterministic fallback summary: no model, never touches the prompt."""

from __future__ import annotations


def template_summary(*, skill: str | None, gate: str, reason: str) -> str:
    what = f"skill {skill}" if skill else "a protected action"
    return f"Requests use of {what} (gate {gate}): {reason}"


class TemplateSummarizer:
    async def summarize(self, *, prompt: str, skill: str | None, gate: str, reason: str) -> str:
        return template_summary(skill=skill, gate=gate, reason=reason)
