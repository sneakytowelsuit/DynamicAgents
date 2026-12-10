"""Haiku classifier run through the Claude CLI (user's subscription login, no API key)."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable, Sequence
from typing import Any

from hollow.core.types import SkillManifest
from hollow.router.llm import _SYSTEM, Classification


class ClaudeCLIClassifier:
    """`LLMClassifier` backed by ``claude_agent_sdk.query``: no tools, no settings, no skills.

    Uses the SDK's ``output_format`` json_schema for structured output, falling back to strict
    JSON parsing of the text result. ``query_fn`` is injectable for offline tests.
    """

    def __init__(
        self,
        *,
        model: str = "claude-haiku-5-5",
        cli_path: str | None = None,
        timeout: float | None = 30.0,
        max_turns: int = 2,
        query_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.model = model
        self._cli_path = cli_path
        self._timeout = timeout
        self._max_turns = max_turns
        self._query_fn = query_fn

    def check_config(self) -> str | None:
        path = self._cli_path or os.environ.get("HOLLOW_CLAUDE_CLI")
        if path and not (os.path.isfile(path) and os.access(path, os.X_OK)):
            return f"claude CLI {path!r} is not an executable file"
        return None

    @staticmethod
    def schema(skills: Sequence[SkillManifest]) -> dict[str, Any]:
        from hollow.router.llm import AnthropicClassifier

        return AnthropicClassifier.schema(skills)

    def _options(self, skills: Sequence[SkillManifest]) -> Any:
        from claude_agent_sdk import ClaudeAgentOptions  # lazy

        catalog = "\n".join(f"- {s.name}: {s.description}" for s in skills)
        return ClaudeAgentOptions(
            model=self.model,
            system_prompt=f"{_SYSTEM}\n\nSkills:\n{catalog}",
            tools=[],
            skills=[],
            setting_sources=[],
            strict_mcp_config=True,
            max_turns=self._max_turns,
            output_format={"type": "json_schema", "schema": self.schema(skills)},
            cli_path=self._cli_path or os.environ.get("HOLLOW_CLAUDE_CLI"),
            env={"CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "1"},
        )

    async def _run(self, prompt: str, options: Any) -> Any:
        query_fn = self._query_fn
        if query_fn is None:
            from claude_agent_sdk import query as query_fn  # lazy
        result = None
        async for msg in query_fn(prompt=f"<request>\n{prompt}\n</request>", options=options):
            if type(msg).__name__ == "ResultMessage":
                result = msg
        if result is None:
            raise RuntimeError("claude CLI returned no result")
        return result

    async def classify(self, prompt: str, skills: Sequence[SkillManifest]) -> Classification:
        options = self._options(skills)
        res = await asyncio.wait_for(self._run(prompt, options), self._timeout)
        if getattr(res, "is_error", False):
            raise RuntimeError(f"claude CLI error: {getattr(res, 'subtype', '?')}")
        data = getattr(res, "structured_output", None)
        try:
            if data is None:
                data = json.loads(getattr(res, "result", None) or "")
            scores = [(str(i["skill"]), float(i["probability"])) for i in data["skills"]]
        except (ValueError, KeyError, TypeError) as e:
            raise RuntimeError("unparseable classifier output from claude CLI") from e
        usage = dict(getattr(res, "usage", None) or {})
        usage["cost_usd"] = getattr(res, "total_cost_usd", None)
        usage["duration_ms"] = getattr(res, "duration_ms", None)
        return Classification(scores, usage, self.model)
