"""Skill loading: the ONE function both enforcement points call.

A skill's tools stay unavailable until its LOAD-stage gates pass. The Claude adapter's native
`Skill` tool hook and the gateway's `load_skill` MCP tool both call `load_skill`, so they run
the same gates through the same engine, record the same unlock in the same ledger (and the
durable ledger store, which is what lets the gateway authorize calls without a warm harness
session), and return the same model-facing text on a denial.

`load_skill` performs no I/O of its own beyond the engine and the stores. The events it wants
emitted come back as data (`LoadResult.events`) and halting the harness is the caller's job
(`LoadResult.halt`): one harness can interrupt a turn, the gateway can only answer the call.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from hollow.core import problems as P
from hollow.core.gates import GateEngine
from hollow.core.runtime import decision_summary, halted_data
from hollow.core.types import (
    CapabilityLedger,
    Decision,
    LedgerEntry,
    LedgerStore,
    Problem,
    RequestContext,
    SkillManifest,
    Stage,
    Verdict,
)

log = logging.getLogger(__name__)

NO_BYPASS = (
    " Do not try to read the skill's files or work around this; tell the user what was blocked."
)


@dataclass
class LoadResult:
    skill: SkillManifest
    decision: Decision
    #: (event type, data) the caller emits, in order: `gate`, then `skill_loaded`, or
    #: `approval_requested`* / `halted`.
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    #: model-facing refusal text and its RFC 9457 problem (None when allowed)
    text: str | None = None
    problem: Problem | None = None
    halt: bool = False
    halt_reasons: list[str] = field(default_factory=list)

    @property
    def allowed(self) -> bool:
        return self.decision.allowed

    @property
    def model_text(self) -> str | None:
        """`text` plus the problem+json line, as the model reads it."""
        if self.text is None:
            return None
        return P.with_problem(self.text, self.problem) if self.problem else self.text

    @property
    def pending(self) -> bool:
        return self.decision.verdict is Verdict.PENDING


def entry_for(skill: SkillManifest, *, at: float | None = None) -> LedgerEntry:
    return LedgerEntry(skill.name, tuple(skill.allowed_tools), skill.digest, at or time.time())


async def load_skill(
    engine: GateEngine,
    ctx: RequestContext,
    skill: SkillManifest,
    ledger: CapabilityLedger,
    ledgers: LedgerStore | None = None,
    *,
    loaded: bool = False,
) -> LoadResult:
    """Run the skill's LOAD gates; when they pass, unlock its tools in `ledger` and record the
    unlock in `ledgers`. `loaded=True` (the skill already is) skips the gates and just
    (re-)asserts the unlock, so a repeated load is cheap and never re-asks for approval."""
    if loaded:
        decision = Decision(Stage.LOAD, skill.name, Verdict.ALLOW, False, ())
        res = LoadResult(skill, decision)
    else:
        decision = await engine.evaluate(Stage.LOAD, ctx, skill)
        res = LoadResult(skill, decision, [("gate", decision_summary(decision))])
    if decision.allowed:
        ledger.unlock(skill)
        if ledgers is not None:
            await ledgers.record(ctx.session_id, ctx.principal.subject, entry_for(skill))
        if not loaded:
            res.events.append(
                ("skill_loaded", {"skill": skill.name, "unlocked_tools": list(skill.allowed_tools)})
            )
        return res
    _refuse(res)
    return res


def _refuse(res: LoadResult) -> None:
    """Fill `res` (text, problem, events, halt) for a denied or pending LOAD decision."""
    skill, decision = res.skill, res.decision
    reasons = P.model_reasons(decision.reasons, "a gate denied it")
    prob = decision.problem()
    res.problem = prob
    if decision.halt:
        res.halt = True
        res.halt_reasons = list(decision.reasons or [reasons])
        res.events.append(("halted", halted_data(res.halt_reasons, [decision], skill=skill.name)))
        head = P.model_headline(prob) if prob else f"BLOCKED (cannot be approved): {reasons}."
        res.text = (
            f"{head} The request is halted: skill '{skill.name}' failed a required gate."
            " Tell the user it was blocked, why, and what they can do instead; do not"
            " suggest asking anyone to approve it."
        )
        return
    if decision.verdict is Verdict.PENDING:
        for o in decision.outcomes:
            if o.result.verdict is Verdict.PENDING:
                res.events.append(
                    (
                        "approval_requested",
                        {
                            "approval_id": o.result.approval_id,
                            "skill": skill.name,
                            "gate": o.gate,
                            "reason": o.result.reason,
                            **({"problem": o.problem.to_dict()} if o.problem else {}),
                        },
                    )
                )
        ids = ", ".join(
            sorted({o.result.approval_id for o in decision.outcomes if o.result.approval_id})
        )
        head = (
            P.model_headline(prob)
            if prob
            else f"WAITING FOR APPROVAL (approval id {ids}): {reasons}."
        )
        body = (
            f"{head} Skill '{skill.name}' will load once it is approved. Tell the user "
            "it is waiting for approval and who can approve it, then stop; the session "
            "continues automatically when it is decided." + NO_BYPASS
        )
        res.text = body
        return
    head = P.model_headline(prob) if prob else f"BLOCKED (cannot be approved): {reasons}."
    if prob is not None and prob.extensions.get("can_rerequest") is not None:
        # A REJECTED approval (approvals v2): the user may ask again via the UI.
        can = bool(prob.extensions.get("can_rerequest"))
        advice = (
            "You may suggest they use 'Request again' (optionally with a justification)."
            if can
            else "Re-requesting isn't available right now (cooldown or limit reached)."
        )
        body = (
            f"{head} Skill '{skill.name}' was rejected by an approver. Tell the user, "
            f"and do not retry it yourself. {advice}" + NO_BYPASS
        )
    else:
        body = (
            f"{head} Skill '{skill.name}' was denied by a gate. Tell the user it was blocked "
            "and what they can do instead; do not suggest asking anyone to approve it." + NO_BYPASS
        )
    res.text = body
