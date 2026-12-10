"""Router backed by TypeSafe AI's Jev "System One" decision model (`typesafe_sdk`).

SDK facts (typesafe_sdk 0.7.6): `AsyncTypeSafeClient(api_key=None, model=None, timeout=...)`
reads TYPESAFE_API_KEY; `await client.system_one(state, questions, model=...)` returns a
`SystemOneResponse` with `.answers[qid]` (also `.choices[qid]`) -> `ChoiceAnswer(choice,
confidence, probabilities: dict[label, float])` and `.usage` (input_tokens/output_tokens).

Strategies:
* ``per_skill`` (default, multi-label): one Choice question per skill, id = skill name,
  options ``load`` / ``skip``. Select skills with P(load) >= threshold.
* ``single_choice``: one Choice over all skill names plus ``none``; picks up to ``top_k``
  skills whose probability >= threshold.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from hollow.core.types import RequestContext, RouteResult, SkillManifest, SkillPrediction
from hollow.router.health import HealthTracker

LOAD = "load"
SKIP = "skip"
NONE_LABEL = "none"
MAX_OPTIONS = 255
DEFAULT_MAX_PROMPT_CHARS = 112_000  # backstop only: ~28k tokens = 32k context - 4k margin

_LOAD_SUFFIX = " Choose this when the request needs this capability to be completed."
_SKIP_TEXT = (
    "Choose this when the request does NOT need this capability: it is unrelated, or can be "
    "completed without it."
)


def truncate_prompt(prompt: str, max_chars: int) -> str:
    if len(prompt) <= max_chars:
        return prompt
    head = max_chars * 2 // 3
    tail = max_chars - head
    return prompt[:head] + "\n[...truncated...]\n" + prompt[-tail:]


class JevRouter:
    name = "jev"

    def __init__(
        self,
        client: Any | None = None,
        *,
        model: str = "jev-latest",
        threshold: float = 0.5,
        strategy: Literal["per_skill", "single_choice"] = "per_skill",
        top_k: int = 3,
        batch_size: int = 64,
        max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        probe_on_start: bool = True,
        key_present: bool = True,
    ) -> None:
        if strategy not in ("per_skill", "single_choice"):
            raise ValueError(f"unknown jev strategy {strategy!r}")
        self._client = client
        self._client_kwargs = {
            k: v
            for k, v in {"api_key": api_key, "base_url": base_url, "timeout": timeout}.items()
            if v is not None
        }
        self.model = model
        self.threshold = threshold
        self.strategy = strategy
        self.top_k = top_k
        self.batch_size = max(1, min(batch_size, MAX_OPTIONS))
        self.max_prompt_chars = max_prompt_chars
        self.probe_on_start = probe_on_start
        self.tracker = HealthTracker("jev")
        self.key_present = key_present

    def _get_client(self) -> Any:
        if self._client is None:
            from typesafe_sdk import AsyncTypeSafeClient  # lazy: keep core provider-free

            self._client = AsyncTypeSafeClient(model=self.model, **self._client_kwargs)
        return self._client

    # -- question construction -------------------------------------------------------

    @staticmethod
    def _choice(criteria: Mapping[str, str], instructions: str) -> Any:
        from typesafe_sdk import Choice

        return Choice(instructions=instructions, criteria=dict(criteria))

    def _per_skill_question(self, skill: SkillManifest) -> Any:
        return self._choice(
            {
                LOAD: f"Capability '{skill.name}': {skill.description}.{_LOAD_SUFFIX}",
                SKIP: _SKIP_TEXT,
            },
            f"Does the user's request need the '{skill.name}' capability?",
        )

    async def route(
        self, prompt: str, skills: Sequence[SkillManifest], ctx: RequestContext
    ) -> RouteResult:
        try:
            res = await self._route(prompt, skills, ctx)
        except Exception as e:  # classify + remember, then let the caller fall back
            self.tracker.failure(e)
            raise
        if skills:
            self.tracker.success()
        return res

    async def probe(self) -> None:
        """One tiny Choice call (a fraction of a cent) to verify key, model and endpoint."""
        try:
            await self._call(
                "ping",
                {
                    "probe": self._choice(
                        {LOAD: "The text is a greeting.", SKIP: "It is not."}, "Is this a greeting?"
                    )
                },
            )
        except Exception as e:
            self.tracker.failure(e)
            return
        self.tracker.success()

    async def health(self, *, probe: bool = False) -> dict[str, Any]:
        if probe:
            await self.probe()
        return self.tracker.snapshot(
            name=self.name, model=self.model, strategy=self.strategy, key_present=self.key_present
        )

    async def _route(
        self, prompt: str, skills: Sequence[SkillManifest], ctx: RequestContext
    ) -> RouteResult:
        if not skills:
            return RouteResult((), self.name, {"strategy": self.strategy})
        state = truncate_prompt(prompt, self.max_prompt_chars)
        session_ctx = ctx.extra.get("router_context") if ctx and ctx.extra else None
        if session_ctx:
            state = f"[Session context]\n{session_ctx}\n\n[User request]\n{state}"
        if self.strategy == "per_skill":
            scores, usage = await self._per_skill(state, skills)
        else:
            scores, usage = await self._single_choice(state, skills)
        preds = sorted(
            (SkillPrediction(s, p, self.name) for s, p in scores.items() if p >= self.threshold),
            key=lambda x: -x.probability,
        )
        if self.strategy == "single_choice":
            preds = preds[: self.top_k]
        detail = {
            "strategy": self.strategy,
            "model": self.model,
            "threshold": self.threshold,
            "scores": scores,
            "usage": usage,
        }
        return RouteResult(tuple(preds), self.name, detail)

    # -- strategies ------------------------------------------------------------------

    async def _call(self, state: str, questions: dict[str, Any]) -> Any:
        return await self._get_client().system_one(
            state=state, questions=questions, model=self.model
        )

    @staticmethod
    def _add_usage(total: dict[str, int], resp: Any) -> None:
        usage = getattr(resp, "usage", None)
        for key in ("input_tokens", "output_tokens"):
            total[key] = total.get(key, 0) + (getattr(usage, key, None) or 0)

    async def _per_skill(
        self, state: str, skills: Sequence[SkillManifest]
    ) -> tuple[dict[str, float], dict[str, int]]:
        scores: dict[str, float] = {}
        usage: dict[str, int] = {}
        batches = [skills[i : i + self.batch_size] for i in range(0, len(skills), self.batch_size)]
        responses = await asyncio.gather(
            *(self._call(state, {s.name: self._per_skill_question(s) for s in b}) for b in batches)
        )
        for batch, resp in zip(batches, responses, strict=True):
            self._add_usage(usage, resp)
            for s in batch:
                ans = resp.answers.get(s.name)
                probs = getattr(ans, "probabilities", None) or {}
                scores[s.name] = float(probs.get(LOAD, 0.0))
        return scores, usage

    async def _single_choice(
        self, state: str, skills: Sequence[SkillManifest]
    ) -> tuple[dict[str, float], dict[str, int]]:
        none_label = NONE_LABEL
        names = {s.name for s in skills}
        while none_label in names:
            none_label = f"_{none_label}_"
        per = MAX_OPTIONS - 1
        batches = [skills[i : i + per] for i in range(0, len(skills), per)]

        def question(batch: Sequence[SkillManifest]) -> Any:
            criteria = {s.name: f"{s.description}.{_LOAD_SUFFIX}" for s in batch}
            criteria[none_label] = (
                "None of the other options: the request needs no special capability."
            )
            return self._choice(
                criteria, "Which capability, if any, does the user's request need most?"
            )

        responses = await asyncio.gather(
            *(self._call(state, {"skill": question(b)}) for b in batches)
        )
        scores: dict[str, float] = {}
        usage: dict[str, int] = {}
        for resp in responses:
            self._add_usage(usage, resp)
            probs = getattr(resp.answers.get("skill"), "probabilities", None) or {}
            for name, p in probs.items():
                if name != none_label and name in names:
                    scores[name] = max(scores.get(name, 0.0), float(p))
        return scores, usage
