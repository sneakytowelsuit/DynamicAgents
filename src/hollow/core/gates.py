"""Gate registry and engine.

A gate is a named predicate. Skills reference gates by name (`hollow-requires`); the engine
evaluates them concurrently, fails closed on any error, and aggregates per `Decision`.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from fnmatch import fnmatchcase
from typing import Any

from hollow.core.approvals import rerequest_status
from hollow.core.config import ApprovalsConfig
from hollow.core.problems import (
    DEFAULT_BASE_URI,
    PROBLEM_APPROVAL_SCHEDULED,
    EngineGateResult,
    gate_problem,
)
from hollow.core.types import (
    Approval,
    ApprovalState,
    ApprovalStore,
    ApproverPolicy,
    Decision,
    GateContext,
    GateOutcome,
    GatePredicate,
    GateResult,
    GateSpec,
    OnDeny,
    Policy,
    RequestContext,
    SkillManifest,
    Stage,
    StandingApprovalStore,
    Verdict,
)

log = logging.getLogger(__name__)
POLICY_GATE = "policy"


class GateRegistry:
    """Named gate predicates. Use the module-level `default_registry` / `gate`, or make an
    isolated one per test or session."""

    def __init__(self) -> None:
        self._gates: dict[str, GateSpec] = {}

    def register(self, spec: GateSpec) -> GateSpec:
        if spec.name in self._gates:
            raise ValueError(f"gate {spec.name!r} is already registered")
        self._gates[spec.name] = spec
        return spec

    def get(self, name: str) -> GateSpec | None:
        return self._gates.get(name)

    def names(self) -> list[str]:
        return sorted(self._gates)

    def __contains__(self, name: object) -> bool:
        return name in self._gates

    def gate(
        self,
        name: str | None = None,
        *,
        on_deny: OnDeny | str = OnDeny.DENY,
        message: str | None = None,
        description: str | None = None,
        approvers: ApproverPolicy | None = None,
    ) -> Callable[[GatePredicate], GatePredicate]:
        """Decorator: `@registry.gate("business_hours", on_deny="ask", message="Closed")`.

        `approvers` (ASK mode) says who may approve, e.g.
        `ApproverPolicy(roles=frozenset({"release-manager"}), min_level="director")`."""

        def decorate(fn: GatePredicate) -> GatePredicate:
            self.register(
                GateSpec(
                    name=name or fn.__name__,
                    predicate=fn,
                    on_deny=OnDeny(on_deny),
                    message=message,
                    description=description or inspect.getdoc(fn),
                    approvers=approvers,
                )
            )
            return fn

        return decorate


default_registry = GateRegistry()
gate = default_registry.gate


def check_policy(policy: Policy, skill_name: str) -> GateResult:
    """Allow/deny globs; deny wins."""
    if any(fnmatchcase(skill_name, g) for g in policy.deny_skills):
        return GateResult.deny(f"skill '{skill_name}' is denied by policy")
    if not any(fnmatchcase(skill_name, g) for g in policy.allow_skills):
        return GateResult.deny(f"skill '{skill_name}' is not allowed by policy")
    return GateResult.allow()


class GateEngine:
    """Evaluates gates. Stateless per call, so it is safe to share across sessions."""

    def __init__(
        self,
        registry: GateRegistry | None = None,
        approvals: ApprovalStore | None = None,
        *,
        timeout_s: float = 10.0,
        default_approvers: ApproverPolicy | None = None,
        approval_ttl_s: float = 7 * 24 * 3600.0,
        base_uri: str = DEFAULT_BASE_URI,
        standing: StandingApprovalStore | None = None,
        approvals_config: ApprovalsConfig | None = None,
    ):
        self.registry = registry or default_registry
        self.approvals = approvals
        self.timeout_s = timeout_s
        # Used for ASK gates that don't declare `approvers`. Fail-safe default: admins only.
        self.default_approvers = default_approvers or ApproverPolicy(min_level="admin")
        self.approval_ttl_s = approval_ttl_s
        self.standing = standing  # approvals v2: matching standing approvals auto-grant
        # Unwired (None): v1 behaviour, approvals are shared at once. The control plane still
        # holds unreviewed approvals back from approvers (summary_review), see server/sessions.
        self.approvals_config = approvals_config or ApprovalsConfig(summary_review="optional")
        self.base_uri = base_uri  # RFC 9457 problem type base (config: problems.base_uri)

    async def preconditions(self, ctx: RequestContext, names: Sequence[str]) -> Decision:
        return await self._decide(Stage.PRECONDITION, ctx, None, names, override=None)

    async def evaluate(self, stage: Stage, ctx: RequestContext, skill: SkillManifest) -> Decision:
        policy = check_policy(ctx.policy, skill.name)
        if policy.verdict is not Verdict.ALLOW:
            outcome = self._with_problem(
                GateOutcome(POLICY_GATE, policy, OnDeny.DENY),
                GateContext(stage, ctx, skill),
                category="policy",
            )
            return _aggregate(stage, skill.name, [outcome])
        return await self._decide(stage, ctx, skill, skill.requires, override=skill.on_deny)

    async def _decide(
        self,
        stage: Stage,
        ctx: RequestContext,
        skill: SkillManifest | None,
        names: Sequence[str],
        override: OnDeny | None,
    ) -> Decision:
        gctx = GateContext(stage=stage, request=ctx, skill=skill)
        outcomes = await asyncio.gather(*(self._run(n, gctx, override) for n in names))
        return _aggregate(stage, skill.name if skill else None, list(outcomes))

    async def _run(self, name: str, gctx: GateContext, override: OnDeny | None) -> GateOutcome:
        spec = self.registry.get(name)
        if spec is None:
            reason = f"gate '{name}' is not registered (failing closed)"
            out = GateOutcome(name, GateResult.deny(reason), _no_ask(override))
            return self._with_problem(out, gctx, category="error")
        mode = override or spec.on_deny
        result, failure = await self._call(spec, gctx)
        if failure:
            mode = _no_ask(mode)  # a broken gate must not be bypassable by approval
        elif result.verdict is Verdict.DENY and mode is OnDeny.ASK:
            result = await self._ask(spec, gctx, result)
        return self._with_problem(
            GateOutcome(name, result, mode),
            gctx,
            category=failure,
            approvers=(spec.approvers or self.default_approvers)
            if result.verdict is Verdict.PENDING
            else None,
        )

    def _with_problem(
        self,
        outcome: GateOutcome,
        gctx: GateContext,
        *,
        category: str | None = None,
        approvers: ApproverPolicy | None = None,
    ) -> GateOutcome:
        """Attach the RFC 9457 problem to a non-ALLOW outcome."""
        if outcome.result.verdict is Verdict.ALLOW:
            return outcome
        req = gctx.request
        problem = gate_problem(
            outcome,
            stage=gctx.stage,
            skill=gctx.skill.name if gctx.skill else None,
            base_uri=self.base_uri,
            session_id=req.session_id,
            request_id=req.request_id,
            approvers=approvers,
            category=category,
        )
        return replace(outcome, problem=problem)

    async def _call(self, spec: GateSpec, gctx: GateContext) -> tuple[GateResult, str | None]:
        """Run the predicate. Returns (result, failure) where failure is None, "error" or
        "timeout" (the predicate itself failed; fail closed). Never raises.

        Async predicates run on the loop; sync ones in a worker thread (so they can't block
        other sessions) and must therefore be thread-safe. The timeout applies to both, but a
        timed-out sync predicate's thread cannot be killed; it runs on and its result is dropped.
        """
        try:
            async with asyncio.timeout(self.timeout_s):
                if inspect.iscoroutinefunction(spec.predicate):
                    raw = spec.predicate(gctx)
                else:
                    raw = await asyncio.to_thread(spec.predicate, gctx)
                if inspect.isawaitable(raw):
                    raw = await raw
        except TimeoutError:
            return GateResult.deny(
                f"gate '{spec.name}' timed out after {self.timeout_s}s"
            ), "timeout"
        except Exception as e:
            log.exception("gate %s raised", spec.name)
            return GateResult.deny(f"gate '{spec.name}' errored: {type(e).__name__}: {e}"), "error"
        if isinstance(raw, GateResult):
            if raw.verdict is Verdict.DENY and not raw.reason:
                return GateResult.deny(spec.message or f"gate '{spec.name}' denied"), None
            return raw, None
        if isinstance(raw, bool):
            if raw:
                return GateResult.allow(), None
            return GateResult.deny(spec.message or f"gate '{spec.name}' denied"), None
        bad = f"gate '{spec.name}' returned {type(raw).__name__}, expected bool or GateResult"
        return GateResult.deny(bad), "error"

    async def _ask(self, spec: GateSpec, gctx: GateContext, failed: GateResult) -> GateResult:
        store = self.approvals or gctx.request.approvals
        reason = failed.reason or f"gate '{spec.name}' denied"
        if store is None:
            return GateResult.deny(f"{reason} (approval required but no approval store configured)")
        req = gctx.request
        skill = gctx.skill.name if gctx.skill else None
        key = {"session_id": req.session_id, "skill": skill, "gate": spec.name}
        found: Approval | None = await store.find(**key)
        digest = gctx.skill.digest if gctx.skill else None
        cfg = self.approvals_config
        now = time.time()
        if found is not None:
            stale = _stale_reason(found, digest)
            if found.state is ApprovalState.GRANTED and stale is None:
                if found.effective_at is not None and found.effective_at > now:
                    return _scheduled(found)
                return GateResult.allow()
            if found.state is ApprovalState.GRANTED:
                reason = f"{reason} ({stale}; a new approval is required)"
            elif found.state is ApprovalState.REJECTED:
                return await self._rejected(store, found, key, now)
            elif found.state is ApprovalState.REQUESTED:
                if not found.shared:
                    return EngineGateResult(
                        Verdict.PENDING,
                        f"awaiting approval: {reason}",
                        found.id,
                        None,
                        {"next_steps": [REVIEW_STEP], "shared": False},
                    )
                return GateResult.pending(f"awaiting approval: {reason}", found.id)
        standing = None
        if self.standing is not None:
            standing = await self.standing.find_active(
                requester=req.principal.subject, gate=spec.name, skill=skill, now=now
            )
        created = await store.request(
            **key,
            reason=reason,
            requested_by=req.principal.subject,
            approvers=spec.approvers or self.default_approvers,
            skill_digest=digest,
            expires_at=now + self.approval_ttl_s,
            decision_deadline=now + cfg.decision_deadline_s,
            supersedes=found.id
            if found is not None and found.state is ApprovalState.EXPIRED
            else None,
            shared=standing is not None or cfg.summary_review == "optional",
        )
        if standing is not None and created.state is ApprovalState.REQUESTED:
            try:
                await store.decide(
                    created.id,
                    granted=True,
                    decided_by=standing.created_by,
                    note=f"standing approval {standing.id}",
                    expires_at=now + self.approval_ttl_s,
                    via_standing=standing.id,
                )
                return GateResult.allow()
            except ValueError:  # decided by someone else in the meantime: fall through
                pass
        if not created.shared:
            return EngineGateResult(
                Verdict.PENDING,
                f"awaiting approval: {reason}",
                created.id,
                None,
                {"next_steps": [REVIEW_STEP], "shared": False},
            )
        return GateResult.pending(f"awaiting approval: {reason}", created.id)

    async def _rejected(
        self, store: ApprovalStore, found: Approval, key: dict[str, Any], now: float
    ) -> GateResult:
        """A rejection belongs to one approval: DENY, and say whether the requester may ask again
        (never the model: it may only suggest it)."""
        cfg = self.approvals_config
        history = [
            a
            for a in await store.list_for_session(key["session_id"])
            if a.skill == key["skill"] and a.gate == key["gate"]
        ]
        can, after, why = rerequest_status(
            history,
            now=now,
            cooldown_s=cfg.rerequest_cooldown_s,
            max_rerequests=cfg.max_rerequests,
        )
        note = f": {found.note}" if found.note else ""
        if can:
            step = (
                "The requester can use 'Request again' on the rejected approval and add a "
                "justification for the approvers; you may suggest this but cannot do it."
            )
        elif after is not None:
            step = (
                f"The requester can use 'Request again' after {_fmt(after)} (cooldown); you may "
                "suggest this but cannot do it."
            )
        else:
            step = f"This cannot be requested again: {why}. Ask an admin."
        return EngineGateResult(
            Verdict.DENY,
            f"approval rejected by {found.decided_by}{note}",
            None,
            None,
            {
                "rejected": True,
                "can_rerequest": can,
                "rerequest_after": after,
                "next_steps": [step],
                "approval_id": found.id,
            },
        )


REVIEW_STEP = "Review the summary and send it to approvers."


def _fmt(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))


def _scheduled(a: Approval) -> GateResult:
    assert a.effective_at is not None
    when = _fmt(a.effective_at)
    return EngineGateResult(
        Verdict.PENDING,
        f"approved by {a.decided_by}; takes effect at {when}",
        a.id,
        PROBLEM_APPROVAL_SCHEDULED,
        {
            "effective_at": a.effective_at,
            "next_steps": [
                f"Approved by {a.decided_by} — takes effect at {when}; "
                "the session continues automatically then."
            ],
        },
    )


def _stale_reason(a: Approval, current_digest: str | None) -> str | None:
    """Why a GRANTED approval no longer counts (treated as absent), or None if it is valid."""
    if a.skill_digest and current_digest and a.skill_digest != current_digest:
        return "the skill changed since it was approved"
    if a.expires_at is not None and time.time() > a.expires_at:
        return "the approval expired"
    return None


def _no_ask(mode: OnDeny | None) -> OnDeny:
    return OnDeny.DENY if mode in (None, OnDeny.ASK) else mode


def _aggregate(stage: Stage, skill: str | None, outcomes: list[GateOutcome]) -> Decision:
    halt = any(o.result.verdict is Verdict.DENY and o.on_deny is OnDeny.HALT for o in outcomes)
    verdicts = {o.result.verdict for o in outcomes}
    if halt or Verdict.DENY in verdicts:
        verdict = Verdict.DENY
    elif Verdict.PENDING in verdicts:
        verdict = Verdict.PENDING
    else:
        verdict = Verdict.ALLOW
    return Decision(stage, skill, verdict, halt, tuple(outcomes))
