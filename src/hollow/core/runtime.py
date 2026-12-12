"""HollowRuntime: preflight (lifecycle steps 1-3) and run (4-5) for one request.

Holds no per-request mutable state, so one instance serves N concurrent sessions.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from hollow.core import problems as P
from hollow.core.config import HollowConfig
from hollow.core.gates import GateEngine, check_policy
from hollow.core.types import (
    Decision,
    GateOutcome,
    HarnessAdapter,
    HollowEvent,
    LedgerStore,
    Plan,
    RequestContext,
    Router,
    RouteResult,
    SkillBundle,
    SkillManifest,
    SkillSource,
    Stage,
    Verdict,
)
from hollow.sources.base import materialize
from hollow.sources.composite import CompositeSkillSource

log = logging.getLogger(__name__)
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

#: Builds the harness adapter for one request. It receives the Plan (plan.request has the
#: session); the factory closes over the GateEngine / per-session ledger store it needs.
AdapterFactory = Callable[[Plan], HarnessAdapter]


class HollowRuntime:
    def __init__(
        self,
        config: HollowConfig,
        sources: SkillSource | Sequence[SkillSource],
        engine: GateEngine,
        router: Router | None,
        adapter_factory: AdapterFactory,
        *,
        ledgers: LedgerStore | None = None,
    ):
        self.config = config
        if isinstance(sources, Sequence):
            sources = CompositeSkillSource(list(sources), on_conflict=config.on_conflict)
        self.sources: SkillSource = sources
        self.engine = engine
        self.router = router
        self.adapter_factory = adapter_factory
        self.ledgers = ledgers  # durable ledger: rehydration revokes skills whose gates fail

    # -- steps 1-3 ---------------------------------------------------------------------

    async def preflight(self, ctx: RequestContext) -> Plan:
        all_skills = list(await self.sources.list_skills())
        hidden: dict[str, str] = {}
        notes: list[str] = []
        decisions: list[Decision] = []

        # Policy-denied skills are hidden silently (no note: don't advertise them).
        candidates: list[SkillManifest] = []
        for m in all_skills:
            res = check_policy(ctx.policy, m.name)
            if res.verdict is Verdict.ALLOW:
                candidates.append(m)
            else:
                hidden[m.name] = res.reason or "denied by policy"

        # 1. preconditions: any failure (or pending approval) ends the request.
        if self.config.preconditions:
            pre = await self.engine.preconditions(ctx, self.config.preconditions)
            decisions.append(pre)
            if not pre.allowed:
                reasons = tuple(pre.reasons) or ("precondition failed",)
                return Plan(ctx, True, reasons, (), hidden, None, tuple(decisions))

        # 2. route (a router failure must not break the request: gates still run at LOAD)
        route: RouteResult | None = None
        if self.router is not None:
            try:
                route = await self.router.route(ctx.prompt, candidates, ctx)
            except Exception:
                log.exception("router %s failed; continuing without routing", self.router.name)

        # 3. ROUTE-stage gates for predicted skills
        by_name = {m.name: m for m in candidates}
        predicted = [
            by_name[p.skill] for p in (route.predictions if route else ()) if p.skill in by_name
        ]
        route_decisions = await asyncio.gather(
            *(self.engine.evaluate(Stage.ROUTE, ctx, m) for m in predicted)
        )
        halt_reasons: list[str] = []
        for m, d in zip(predicted, route_decisions, strict=True):
            decisions.append(d)
            if d.halt:
                halt_reasons.extend(d.reasons)
            elif not d.allowed:
                hidden[m.name] = "; ".join(d.reasons) or "gate denied"
                notes.append(_hidden_note(m.name, d))
        if halt_reasons:
            return Plan(ctx, True, tuple(halt_reasons), (), hidden, route, tuple(decisions))

        visible = tuple(m for m in candidates if m.name not in hidden)
        notes.extend(ctx.extra.get("context_notes", ()))
        return Plan(ctx, False, (), visible, hidden, route, tuple(decisions), tuple(notes))

    async def rehydrate(self, plan: Plan) -> tuple[Plan, list[HollowEvent]]:
        """Cold start: skills recorded as loaded by earlier turns (`ctx.extra["loaded_skills"]`)
        are re-unlocked only if their LOAD gates pass again. The passing names go to
        `ctx.extra["rehydrated_skills"]` for the adapter; the rest become context notes (and
        gate/approval events), because the model's transcript still believes they are loaded."""
        ctx = plan.request
        names: list[str] = list(ctx.extra.get("loaded_skills") or ())
        visible = {m.name: m for m in plan.visible_skills}
        ok: list[str] = []
        notes: list[str] = []
        events: list[HollowEvent] = []

        def ev(type_: Any, **data: Any) -> HollowEvent:
            return HollowEvent(type_, ctx.session_id, ctx.request_id, data)

        for name in names:
            m = visible.get(name)
            if m is None:
                notes.append(f"Skill '{name}' was loaded earlier but is not available now.")
                await self._revoke(ctx.session_id, name)
                continue
            d = await self.engine.evaluate(Stage.LOAD, ctx, m)
            if d.allowed:
                ok.append(name)
                continue
            await self._revoke(ctx.session_id, name)
            events.append(ev("gate", **decision_summary(d), rehydrated=True))
            for o in d.outcomes:
                if o.result.verdict is Verdict.PENDING:
                    events.append(_approval_event(ev, d, o))
            why = P.model_reasons(d.reasons, "a gate failed")
            notes.append(
                f"Skill '{name}' was loaded earlier but its gates no longer pass ({why}). "
                "Its tools are locked again; tell the user."
            )
        ctx.extra["rehydrated_skills"] = ok
        return replace(plan, context_notes=(*plan.context_notes, *notes)), events

    async def _revoke(self, session_id: str, skill: str) -> None:
        if self.ledgers is None:
            return
        try:
            await self.ledgers.revoke(session_id, skill)
        except Exception:
            log.exception("could not revoke %s from the session ledger", skill)

    # -- steps 4-5 ---------------------------------------------------------------------

    async def run(self, ctx: RequestContext) -> AsyncIterator[HollowEvent]:
        def ev(type_: Any, **data: Any) -> HollowEvent:
            return HollowEvent(type_, ctx.session_id, ctx.request_id, data)

        try:
            plan = await self.preflight(ctx)
        except Exception as e:
            log.exception("preflight failed")
            yield ev("error", message=f"preflight failed: {type(e).__name__}: {e}")
            return

        yield ev("plan", **plan_summary(plan))
        for d in plan.decisions:
            yield ev("gate", **decision_summary(d))
            for o in d.outcomes:
                if o.result.verdict is Verdict.PENDING:
                    yield _approval_event(ev, d, o)
        if plan.halted:
            yield ev("halted", **halted_data(plan.halt_reasons, plan.decisions))
            yield ev("done", halted=True)
            return

        try:
            if ctx.extra.get("loaded_skills"):
                plan, extra_events = await self.rehydrate(plan)
                for e in extra_events:
                    yield e
            workspace = self.workspace_for(ctx.session_id)
            bundles = await self._fetch(plan.visible_skills)
            materialize(bundles, self.skills_dir(workspace), prune=True)
            adapter = self.adapter_factory(plan)
            async for event in adapter.run(plan, workspace):
                yield event
        except Exception as e:
            log.exception("run failed")
            yield ev("error", message=f"{type(e).__name__}: {e}")

    def workspace_for(self, session_id: str) -> Path:
        if not _SAFE_ID.fullmatch(session_id) or ".." in session_id:
            raise ValueError(f"unsafe session id {session_id!r}")
        # Absolute: subprocesses run with cwd=workspace, so relative paths (the default
        # `.state/sessions`) would otherwise be resolved twice (found in the container E2E).
        return (self.config.workspace_root / session_id).resolve()

    def skills_dir(self, workspace: Path) -> Path:
        """Where visible skills are materialized for a workspace (config.skills_subdir)."""
        return workspace / self.config.skills_subdir

    async def _fetch(self, skills: Sequence[SkillManifest]) -> list[SkillBundle]:
        return list(await asyncio.gather(*(self.sources.fetch(m.name) for m in skills)))


def _hidden_note(name: str, d: Decision) -> str:
    reasons = P.model_reasons(d.reasons, "a gate failed")
    if d.verdict is Verdict.PENDING:
        return f"Skill '{name}' is unavailable until approved: {reasons}"
    return f"Skill '{name}' is unavailable: {reasons}"


def decision_summary(d: Decision) -> dict[str, Any]:
    """The `gate` event payload. `problem` (RFC 9457, see Decision.problem) is absent when
    allowed; each outcome carries its own `problem` when it failed."""
    out = _decision_fields(d)
    prob = d.problem()
    if prob is not None:
        out["problem"] = prob.to_dict()
    return out


def halted_data(
    reasons: Sequence[str], decisions: Sequence[Decision], **extra: Any
) -> dict[str, Any]:
    """The `halted` event payload: `reasons` (kept) + `problems` (every failed gate problem
    of the halting decisions, most urgent first)."""
    probs = []
    for d in decisions:
        if d.halt or (d.stage is Stage.PRECONDITION and not d.allowed):
            p = d.problem()
            if p is not None:
                probs.append(p.to_dict())
    return {"reasons": list(reasons), "problems": probs, **extra}


def _decision_fields(d: Decision) -> dict[str, Any]:
    return {
        "stage": d.stage.value,
        "skill": d.skill,
        "verdict": d.verdict.value,
        "halt": d.halt,
        "reasons": d.reasons,
        "outcomes": [
            {
                "gate": o.gate,
                "verdict": o.result.verdict.value,
                "reason": o.result.reason,
                "on_deny": o.on_deny.value,
                "approval_id": o.result.approval_id,
                **({"problem": o.problem.to_dict()} if o.problem else {}),
            }
            for o in d.outcomes
        ],
    }


def plan_summary(plan: Plan) -> dict[str, Any]:
    return {
        "halted": plan.halted,
        "halt_reasons": list(plan.halt_reasons),
        "visible": [m.name for m in plan.visible_skills],
        "hidden": dict(plan.hidden_skills),
        "predictions": [
            {"skill": p.skill, "probability": p.probability, "backend": p.backend}
            for p in (plan.route.predictions if plan.route else ())
        ],
        "notes": list(plan.context_notes),
    }


def _approval_event(ev: Callable[..., HollowEvent], d: Decision, o: GateOutcome) -> HollowEvent:
    return ev(
        "approval_requested",
        approval_id=o.result.approval_id,
        skill=d.skill,
        gate=o.gate,
        reason=o.result.reason,
        **({"problem": o.problem.to_dict()} if o.problem else {}),
    )
