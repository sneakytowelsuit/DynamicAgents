"""Layered router: triggers (free) + Jev (small prompts) or LLM (large), with fallbacks."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from typing import Any

from hollow.core.types import (
    RequestContext,
    Router,
    RouteResult,
    SkillManifest,
    SkillPrediction,
)
from hollow.router.triggers import TriggerRouter


def estimate_tokens(text: str) -> int:
    return len(text) // 4 + 1


class LayeredRouter:
    name = "layered"

    def __init__(
        self,
        *,
        triggers: Router | None = None,
        jev: Router | None = None,
        llm: Router | None = None,
        small_prompt_tokens: int = 2000,
        jev_context_tokens: int = 32_000,
        jev_timeout: float = 5.0,
        llm_timeout: float = 20.0,
    ) -> None:
        self.triggers = triggers if triggers is not None else TriggerRouter()
        self.jev = jev
        self.llm = llm
        self.small_prompt_tokens = min(small_prompt_tokens, jev_context_tokens)
        self.jev_context_tokens = jev_context_tokens
        self.jev_timeout = jev_timeout
        self.llm_timeout = llm_timeout

    async def route(
        self, prompt: str, skills: Sequence[SkillManifest], ctx: RequestContext
    ) -> RouteResult:
        start = time.monotonic()
        errors: dict[str, str] = {}
        path: list[str] = []
        detail: dict[str, Any] = {"path": path, "errors": errors}
        preds: dict[str, SkillPrediction] = {}

        def merge(res: RouteResult) -> None:
            for p in res.predictions:
                cur = preds.get(p.skill)
                if cur is None or p.probability > cur.probability:
                    preds[p.skill] = p

        try:
            t = await self.triggers.route(prompt, skills, ctx)
            merge(t)
            path.append("triggers")
            detail["triggers"] = dict(t.detail)
        except Exception as e:  # advisory: never raise
            errors["triggers"] = f"{type(e).__name__}: {e}"

        tokens = estimate_tokens(prompt)
        detail["estimated_tokens"] = tokens
        jev_entry = ("jev", self.jev, self.jev_timeout)
        llm_entry = ("llm", self.llm, self.llm_timeout)
        small = tokens < self.small_prompt_tokens
        order = [jev_entry, llm_entry] if small else [llm_entry, jev_entry]
        detail["chosen"] = order[0][0]

        for label, backend, timeout in order:
            if backend is None:
                continue
            if label == "jev" and tokens > self.jev_context_tokens:
                errors["jev"] = "skipped: prompt exceeds Jev context"
                continue
            try:
                res = await asyncio.wait_for(backend.route(prompt, skills, ctx), timeout)
            except TimeoutError:
                errors[label] = f"timeout after {timeout}s"
                continue
            except Exception as e:
                errors[label] = f"{type(e).__name__}: {e}"
                continue
            merge(res)
            path.append(label)
            detail[label] = dict(res.detail)
            detail["backend_used"] = label
            break
        else:
            detail["backend_used"] = None

        detail["latency_s"] = round(time.monotonic() - start, 4)
        ordered = tuple(sorted(preds.values(), key=lambda p: -p.probability))
        return RouteResult(ordered, self.name, detail)
