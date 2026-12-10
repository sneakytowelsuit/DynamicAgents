"""Layered router: triggers (free) first, then Jev for anything that fits its context, else the LLM.

Jev (TypeSafe "System One") is the primary classifier: ~45 ms, deterministic, multi-label and
cheap ($0.042/1M input tokens). Its context is 32k tokens. A prompt is sent to Jev when its
*estimated* size (chars/4) is within ``jev_max_prompt_tokens``; when that is left unset the limit is

    jev_context_tokens (32000) - jev_safety_margin_tokens (4000) - question_overhead(skills)

where the margin absorbs the chars/4 estimator's error (code, non-English text and unusual
unicode tokenize denser than 4 chars/token) and the overhead is one Choice question per skill
(~60 tokens plus the skill description). Larger prompts go to the LLM; Jev (truncated) is only
the fallback if the LLM fails. If Jev errors or times out, the LLM answers instead.

Triggers run first (free) but, by default (``trigger_mode: fallback``), their hits are reported in
``detail["triggers"]`` and only become the answer when no model backend answered: in the eval
they fire on name-mention traps ("a poem about a weather app...") and cost 8 exact-set misses.
``trigger_mode: union`` restores the old behaviour (trigger hits always merged in at P=1.0).
"""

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

JEV_CONTEXT_TOKENS = 32_000
JEV_SAFETY_MARGIN_TOKENS = 4_000
_PER_QUESTION_TOKENS = 60


def estimate_tokens(text: str) -> int:
    return len(text) // 4 + 1


def question_overhead_tokens(skills: Sequence[SkillManifest]) -> int:
    """Estimated tokens Jev spends on the per-skill questions (not the user prompt)."""
    return sum(_PER_QUESTION_TOKENS + estimate_tokens(s.description) for s in skills)


class LayeredRouter:
    name = "layered"

    def __init__(
        self,
        *,
        triggers: Router | None = None,
        jev: Router | None = None,
        llm: Router | None = None,
        jev_max_prompt_tokens: int | None = None,
        jev_context_tokens: int = JEV_CONTEXT_TOKENS,
        jev_safety_margin_tokens: int = JEV_SAFETY_MARGIN_TOKENS,
        jev_timeout: float = 5.0,
        llm_timeout: float = 20.0,
        small_prompt_tokens: int | None = None,  # deprecated alias of jev_max_prompt_tokens
        disabled: dict[str, str] | None = None,
        trigger_mode: str = "fallback",
    ) -> None:
        if trigger_mode not in ("fallback", "union"):
            raise ValueError(f"trigger_mode must be fallback|union, got {trigger_mode!r}")
        self.trigger_mode = trigger_mode
        if small_prompt_tokens is not None and jev_max_prompt_tokens is None:
            jev_max_prompt_tokens = small_prompt_tokens
        self.triggers = triggers if triggers is not None else TriggerRouter()
        self.jev = jev
        self.llm = llm
        self.jev_max_prompt_tokens = jev_max_prompt_tokens  # None -> computed per request
        self.jev_context_tokens = jev_context_tokens
        self.jev_safety_margin_tokens = jev_safety_margin_tokens
        self.jev_timeout = jev_timeout
        self.llm_timeout = llm_timeout
        self.disabled = dict(disabled or {})  # backend -> why it is missing (config problem)

    def jev_limit(self, skills: Sequence[SkillManifest]) -> int:
        """Largest estimated prompt (tokens) that is sent to Jev."""
        if self.jev_max_prompt_tokens is not None:
            return self.jev_max_prompt_tokens
        return max(
            0,
            self.jev_context_tokens
            - self.jev_safety_margin_tokens
            - question_overhead_tokens(skills),
        )

    # -- health ----------------------------------------------------------------------

    async def health(self, *, probe: bool = False) -> dict[str, Any]:
        comps: dict[str, Any] = {"triggers": {"status": "ok"}}
        for label, backend in (("jev", self.jev), ("llm", self.llm)):
            if backend is None:
                reason = self.disabled.get(label)
                if reason:
                    comps[label] = {"status": "degraded", "reason": reason}
                else:
                    comps[label] = {"status": "disabled", "reason": "not enabled"}
                continue
            h = getattr(backend, "health", None)
            try:
                comps[label] = await h(probe=probe) if h else {"status": "unknown"}
            except Exception as e:  # health must never raise
                comps[label] = {"status": "degraded", "reason": f"{type(e).__name__}: {e}"}
        bad = any(c.get("status") == "degraded" for c in comps.values())
        return {"status": "degraded" if bad else "ok", "router": self.name, "components": comps}

    async def startup(self) -> dict[str, Any]:
        """Start-up checks: key/binary presence always, plus one probe call per backend that has
        ``probe_on_start`` (Jev by default, the LLM only if asked: it is a billable call)."""
        for backend in (self.jev, self.llm):
            h = getattr(backend, "health", None)
            if h is not None:
                await h(probe=bool(getattr(backend, "probe_on_start", False)))
        return await self.health()

    def _degraded(self) -> dict[str, str]:
        out: dict[str, str] = dict(self.disabled)
        for label, backend in (("jev", self.jev), ("llm", self.llm)):
            t = getattr(backend, "tracker", None)
            if t is not None and t.degraded:
                out[label] = t.reason or "degraded"
        return out

    # -- routing ---------------------------------------------------------------------

    async def route(
        self, prompt: str, skills: Sequence[SkillManifest], ctx: RequestContext
    ) -> RouteResult:
        start = time.monotonic()
        errors: dict[str, str] = {}
        path: list[str] = []
        detail: dict[str, Any] = {"path": path, "errors": errors}
        preds: dict[str, SkillPrediction] = {}

        trigger_preds: dict[str, SkillPrediction] = {}

        def merge(res: RouteResult) -> None:
            for p in res.predictions:
                cur = preds.get(p.skill)
                if cur is None or p.probability > cur.probability:
                    preds[p.skill] = p

        try:
            t = await self.triggers.route(prompt, skills, ctx)
            if self.trigger_mode == "union":
                merge(t)
            else:
                trigger_preds = {p.skill: p for p in t.predictions}
            path.append("triggers")
            detail["triggers"] = dict(t.detail)
        except Exception as e:  # advisory: never raise
            errors["triggers"] = f"{type(e).__name__}: {e}"

        tokens = estimate_tokens(prompt)
        limit = self.jev_limit(skills)
        detail["estimated_tokens"] = tokens
        detail["jev_limit_tokens"] = limit
        fits = tokens <= limit
        jev_entry = ("jev", self.jev, self.jev_timeout)
        llm_entry = ("llm", self.llm, self.llm_timeout)
        order = [jev_entry, llm_entry] if fits else [llm_entry, jev_entry]
        detail["chosen"] = order[0][0]
        if not fits:
            detail["jev_skipped"] = f"prompt ~{tokens} tokens exceeds Jev budget {limit}"

        for label, backend, timeout in order:
            if backend is None:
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
            if label == "jev" and not fits:
                detail["jev_truncated"] = True
            break
        else:
            detail["backend_used"] = None

        if detail["backend_used"] is None and trigger_preds:
            preds.update(trigger_preds)  # nothing smarter answered: triggers are all we have
            detail["triggers_used"] = True
        degraded = self._degraded()
        if degraded:
            detail["degraded"] = degraded
        detail["latency_s"] = round(time.monotonic() - start, 4)
        ordered = tuple(sorted(preds.values(), key=lambda p: -p.probability))
        return RouteResult(ordered, self.name, detail)
