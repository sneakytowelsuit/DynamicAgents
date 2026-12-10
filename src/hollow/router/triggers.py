"""Free, deterministic router: each skill's `triggers` regex (case-insensitive)."""

from __future__ import annotations

import re
from collections.abc import Sequence

from hollow.core.types import RequestContext, RouteResult, SkillManifest, SkillPrediction


class TriggerRouter:
    name = "triggers"

    async def route(
        self, prompt: str, skills: Sequence[SkillManifest], ctx: RequestContext
    ) -> RouteResult:
        hits: list[SkillPrediction] = []
        errors: dict[str, str] = {}
        for skill in skills:
            if not skill.triggers:
                continue
            try:
                matched = re.search(skill.triggers, prompt, re.IGNORECASE) is not None
            except re.error as e:
                errors[skill.name] = f"invalid trigger regex: {e}"
                continue
            if matched:
                hits.append(SkillPrediction(skill.name, 1.0, self.name))
        detail: dict[str, object] = {"matched": [h.skill for h in hits]}
        if errors:
            detail["errors"] = errors
        return RouteResult(tuple(hits), self.name, detail)
