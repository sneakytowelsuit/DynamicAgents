"""Gate registry and engine.

A gate is a named predicate. Skills reference gates by name (`hollow-requires`); the engine
evaluates them concurrently, fails closed on any error, and aggregates per `Decision`.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from typing import Any

from hollow.core.approvals import rerequest_status
from hollow.core.config import ApprovalsConfig, SkillGateRule
from hollow.core.jcs import same_json
from hollow.core.problems import (
    DEFAULT_BASE_URI,
    PROBLEM_APPROVAL_SCHEDULED,
    EngineGateResult,
    gate_problem,
    validate_suggestions,
)
from hollow.core.toolgate import approver_details
from hollow.core.types import (
    Approval,
    ApprovalScope,
    ApprovalState,
    ApprovalStore,
    ApproverPolicy,
    Decision,
    GateContext,
    GateOutcome,
    GatePredicate,
    GateResult,
    GateSpec,
    McpServerSpec,
    OnDeny,
    Policy,
    RequestContext,
    SkillManifest,
    Stage,
    StandingApprovalStore,
    ToolCall,
    Verdict,
)

log = logging.getLogger(__name__)
POLICY_GATE = "policy"


class GateRegistry:
    """Named gate predicates. Use the module-level `default_registry` / `gate`, or make an
    isolated one per test or session."""

    def __init__(self) -> None:
        self._gates: dict[str, GateSpec] = {}

    def register(self, spec: GateSpec, *, replace: bool = False) -> GateSpec:
        if spec.name in self._gates and not replace:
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
        scope: ApprovalScope = "call",
    ) -> Callable[[GatePredicate], GatePredicate]:
        """Decorator: `@registry.gate("business_hours", on_deny="ask", message="Closed")`.

        `approvers` (ASK mode) says who may approve, e.g.
        `ApproverPolicy(roles=frozenset({"release-manager"}), min_level="director")`.

        `scope` (ASK mode at the TOOL stage only): "call" (default) = a grant covers these exact
        arguments, once; "tool" = any arguments until the grant expires."""

        def decorate(fn: GatePredicate) -> GatePredicate:
            self.register(
                GateSpec(
                    name=name or fn.__name__,
                    predicate=fn,
                    on_deny=OnDeny(on_deny),
                    message=message,
                    description=description or inspect.getdoc(fn),
                    approvers=approvers,
                    scope=scope,
                )
            )
            return fn

        return decorate


#: Strictness of an on-deny mode, for merging an operator floor with a skill's override.
_STRICT = {OnDeny.ASK: 0, OnDeny.DENY: 1, OnDeny.HALT: 2}


def stricter(a: OnDeny | None, b: OnDeny | None) -> OnDeny | None:
    """halt > deny > ask; None (unset) loses to any mode."""
    if a is None or b is None:
        return a or b
    return a if _STRICT[a] >= _STRICT[b] else b


@dataclass(frozen=True)
class SkillOverlay:
    """The merged operator rules that apply to one skill."""

    requires: tuple[str, ...] = ()
    on_deny: OnDeny | None = None
    tool_requires: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


def overlay_for(rules: Mapping[str, SkillGateRule], skill_name: str) -> SkillOverlay:
    """Union of every `skill_gates` entry whose key (name or glob) matches `skill_name`."""
    req: list[str] = []
    mode: OnDeny | None = None
    tools: dict[str, list[str]] = {}
    for pat, rule in rules.items():
        if not fnmatchcase(skill_name, pat):
            continue
        req += rule.requires
        mode = stricter(mode, rule.on_deny)
        for t, gs in rule.tool_requires.items():
            tools.setdefault(t, []).extend(gs)
    return SkillOverlay(
        tuple(dict.fromkeys(req)), mode, {t: tuple(dict.fromkeys(g)) for t, g in tools.items()}
    )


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
        tool_gates: Mapping[str, Sequence[str]] | None = None,
        servers: Sequence[McpServerSpec] = (),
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
        # Operator tool gates (docs/wave4.md section 3): `tool_gates` globs over harness
        # built-ins ("Bash"); each MCP server's own `tool_gates` globs over its bare tool names.
        self.tool_gates = {k: tuple(v) for k, v in (tool_gates or {}).items()}
        self.approver_fields: dict[str, tuple[str, ...]] = {}
        # Extra sources of approver-visible argument fields (e.g. hollow.policy derives them from
        # an operator AuthZEN mapping). Each maps a call to field names; unioned with the above.
        self.approver_field_sources: list[Callable[[ToolCall], Sequence[str]]] = []
        self.servers = {s.name: s for s in servers}
        self.skill_gates: dict[str, SkillGateRule] = {}

    def configure_skill_gates(self, rules: Mapping[str, SkillGateRule]) -> None:
        """Operator overlay (hollow.yaml `skill_gates`). Every gate it names must be registered:
        a typo here would otherwise silently fail closed at runtime, so refuse to start."""
        for pat, rule in rules.items():
            names = [*rule.requires, *(g for gs in rule.tool_requires.values() for g in gs)]
            unknown = sorted({n for n in names if self.registry.get(n) is None})
            if unknown:
                raise ValueError(f"skill_gates[{pat!r}] names unregistered gate(s): {unknown}")
        self.skill_gates = dict(rules)

    def effective_requires(self, skill: SkillManifest) -> tuple[tuple[str, ...], OnDeny | None]:
        """LOAD-stage gate names (operator first) and the skill-level on-deny override."""
        ov = overlay_for(self.skill_gates, skill.name)
        names = tuple(dict.fromkeys([*ov.requires, *skill.requires]))
        return names, stricter(skill.on_deny, ov.on_deny)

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
        # Operator overlay (union). Operator gates are never run under the skill's own on-deny
        # override (a skill must not weaken them); the operator's own on_deny is their floor.
        ov = overlay_for(self.skill_gates, skill.name)
        skill_mode = stricter(skill.on_deny, ov.on_deny)
        pairs = [(n, ov.on_deny) for n in ov.requires]
        pairs += [(n, skill_mode) for n in skill.requires if n not in ov.requires]
        gctx = GateContext(stage=stage, request=ctx, skill=skill)
        outcomes = await asyncio.gather(*(self._run(n, gctx, m) for n, m in pairs))
        return _aggregate(stage, skill.name, list(outcomes))

    # -- TOOL stage (docs/wave4.md section 3) ---------------------------------------------

    def configure_tools(
        self,
        tool_gates: Mapping[str, Sequence[str]],
        servers: Sequence[McpServerSpec],
        approver_fields: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        """Set the operator tool gates after construction (the host does this from its config).
        `approver_fields` (globs over full names of built-ins and gateway-local tools) is the
        counterpart of each server's own `approver_fields`."""
        self.tool_gates = {k: tuple(v) for k, v in tool_gates.items()}
        self.approver_fields = {k: tuple(v) for k, v in (approver_fields or {}).items()}
        self.servers = {s.name: s for s in servers}

    def approver_fields_for(self, call: ToolCall) -> tuple[str, ...]:
        """Argument fields the operator lets approvers see for this call (union of matches)."""
        names: list[str] = []
        spec = self.servers.get(call.server) if call.server else None
        if spec is not None:
            bare = call.tool if call.tool is not None else call.name
            for pat, fields in spec.approver_fields.items():
                if fnmatchcase(bare, pat):
                    names.extend(fields)
        else:
            for pat, fields in self.approver_fields.items():
                if fnmatchcase(call.name, pat):
                    names.extend(fields)
        for source in self.approver_field_sources:
            names.extend(source(call))
        return tuple(dict.fromkeys(names))

    def gates_for_tool(self, call: ToolCall, skill: SkillManifest | None) -> tuple[str, ...]:
        """Operator gates UNION the skill's `hollow-tool-requires` for this call. A skill can
        only add gates; there is no way to subtract the operator's. Order: operator first, no
        duplicates."""
        names: list[str] = []
        spec = self.servers.get(call.server) if call.server else None
        if spec is not None:
            bare = call.tool if call.tool is not None else call.name
            for pat, gates in spec.tool_gates.items():
                if fnmatchcase(bare, pat):
                    names.extend(gates)
        else:
            # Harness built-ins, and gateway-local tools (skill scripts): globs over the full name.
            for pat, gates in self.tool_gates.items():
                if fnmatchcase(call.name, pat):
                    names.extend(gates)
        if skill is not None:
            merged = [*overlay_for(self.skill_gates, skill.name).tool_requires.items()]
            for pat, gates in [*merged, *skill.tool_requires.items()]:
                if pat == call.name or fnmatchcase(call.name, pat):
                    names.extend(gates)
        return tuple(dict.fromkeys(names))

    async def evaluate_tool(
        self, ctx: RequestContext, skill: SkillManifest | None, call: ToolCall
    ) -> Decision:
        """Judge one tool call. ALLOW with no gates applying (the common case: costs nothing).

        Skill-level policy (allow/deny globs) is NOT re-checked here; the ledger already
        decided the tool may be used. Gates run through the same machinery as the other stages
        (on-deny modes, problems, approvals, standing approvals, re-request limits), except
        that a skill's `hollow-on-deny` does not override a tool gate's own mode.

        For ASK gates the approval key is (session, skill, gate, tool[, args_digest]) where
        args_digest is part of it only for scope "call". A valid `call`-scope grant makes the
        decision ALLOW but is NOT used up here: its id is in `Decision.consume`, and the
        enforcement point must call `consume()` immediately before it performs the call."""
        names = self.gates_for_tool(call, skill)
        if not names:
            return Decision(Stage.TOOL, skill.name if skill else None, Verdict.ALLOW, False, ())
        gctx = GateContext(stage=Stage.TOOL, request=ctx, skill=skill, tool=call)
        outcomes = await asyncio.gather(*(self._run(n, gctx, None) for n in names))
        d = _aggregate(Stage.TOOL, skill.name if skill else None, list(outcomes))
        if not d.allowed:
            return d
        ids = []
        for o in outcomes:
            spec = self.registry.get(o.gate)
            if o.result.approval_id and spec is not None and spec.scope == "call":
                ids.append(o.result.approval_id)
        return replace(d, consume=tuple(sorted(set(ids))))

    async def consume(
        self, decision: Decision, ctx: RequestContext, call: ToolCall | None = None
    ) -> Decision | None:
        """Use up the `call`-scope grants an ALLOW decision relies on. Call it at the
        enforcement point, immediately before the downstream call and after anything that can
        fail without side effects (credential lookup), so a failed lookup does not burn the
        approval. None = consumed (go ahead); otherwise a DENY Decision to return instead.

        With `call` (always pass it), each grant that stored its full arguments is checked
        against `call.args` as JSON values (RFC 8785) BEFORE it is used up: the digest only
        found the approval, the arguments decide (SEP-2848 call binding). A mismatch denies and
        leaves the grant unused.

        `ApprovalStore.consume` is atomic: of two concurrent calls on one grant exactly one
        wins, the other is denied (fail closed). Once consumed the grant counts as absent, so
        the next identical call needs a new approval. Trade-off: if the downstream call then
        fails, the grant is spent (at-most-once beats at-least-once for an irreversible
        action); the requester can ask again."""
        if not decision.consume:
            return None
        store = self.approvals or ctx.approvals
        if store is None:
            return self._consume_denied(decision, ctx, "no approval store configured")
        if call is not None:
            for aid in decision.consume:
                try:
                    grant = await store.get(aid)
                except Exception as e:  # store down: fail closed
                    log.exception("approval lookup failed")
                    return self._consume_denied(
                        decision, ctx, f"approval store error ({type(e).__name__})"
                    )
                if (
                    grant is not None
                    and grant.args is not None
                    and not same_json(grant.args, call.args)
                ):
                    return self._consume_denied(
                        decision, ctx, "the arguments differ from the ones that were approved"
                    )
        for aid in decision.consume:
            try:
                await store.consume(aid, at=time.time())
            except (ValueError, KeyError):
                return self._consume_denied(
                    decision, ctx, "it was already used or is no longer valid"
                )
            except Exception as e:  # store down: fail closed
                log.exception("approval consume failed")
                return self._consume_denied(
                    decision, ctx, f"approval store error ({type(e).__name__})"
                )
        return None

    def _consume_denied(self, decision: Decision, ctx: RequestContext, why: str) -> Decision:
        res = EngineGateResult(
            Verdict.DENY,
            f"the approval for this call could not be used: {why}",
            None,
            None,
            {
                "next_steps": [
                    "Approvals for a single call are used once. Retry the call to request a "
                    "new approval; do not repeat it without asking the user."
                ]
            },
        )
        out = GateOutcome("approval", res, OnDeny.DENY)
        out = self._with_problem(out, GateContext(Stage.TOOL, ctx, None), category="denied")
        return Decision(Stage.TOOL, decision.skill, Verdict.DENY, False, (out,))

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
        grant: Approval | None = None
        if spec.reevaluate and mode is OnDeny.ASK:
            grant = await self._usable_grant(spec, gctx)
            if grant is not None:
                gctx = replace(gctx, approval=grant)
        result, failure = await self._call(spec, gctx)
        asked = result.approvers  # who the denial itself names (policy annotation), if anyone
        if failure:
            mode = _no_ask(mode)  # a broken gate must not be bypassable by approval
        elif result.verdict is Verdict.DENY and mode is OnDeny.ASK and result.approvable:
            result = await self._ask(spec, gctx, result)
        elif result.verdict is Verdict.ALLOW and grant is not None:
            result = _grant_result(spec, gctx, grant.id)  # the approval was used: consume it
        return self._with_problem(
            GateOutcome(name, result, mode),
            gctx,
            category=failure,
            approvers=(asked or spec.approvers or self.default_approvers)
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
        res = outcome.result
        suggest: list[str] = []
        if (
            res.suggest
            and res.verdict is Verdict.DENY
            and category not in ("error", "timeout")
            and outcome.on_deny is not OnDeny.HALT
        ):
            suggest = validate_suggestions(
                res.suggest,
                req.extra.get("visible_skills"),
                gctx.skill.name if gctx.skill else None,
            )
        problem = gate_problem(
            outcome,
            stage=gctx.stage,
            skill=gctx.skill.name if gctx.skill else None,
            base_uri=self.base_uri,
            session_id=req.session_id,
            request_id=req.request_id,
            approvers=approvers,
            category=category,
            tool=gctx.tool.name if gctx.tool else None,
            scope=self._scope_of(outcome.gate) if gctx.tool else None,
            suggest=suggest,
        )
        return replace(outcome, problem=problem)

    def _scope_of(self, gate_name: str) -> str | None:
        spec = self.registry.get(gate_name)
        return spec.scope if spec is not None else None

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
            log.error("gate %s timed out after %ss", spec.name, self.timeout_s)
            return GateResult.deny(f"gate '{spec.name}' timed out (system problem)"), "timeout"
        except Exception:
            log.exception("gate %s raised", spec.name)
            # The exception text may come from an external service: it is logged above and
            # never put in the denial (model, UI, HTTP). The reason is fixed hollow wording.
            return GateResult.deny(f"gate '{spec.name}' failed (system problem)"), "error"
        if isinstance(raw, GateResult):
            if raw.verdict is Verdict.DENY and not raw.reason:
                return GateResult.deny(spec.message or f"gate '{spec.name}' denied"), None
            return raw, None
        if isinstance(raw, bool):
            if raw:
                return GateResult.allow(), None
            return GateResult.deny(spec.message or f"gate '{spec.name}' denied"), None
        log.error("gate %s returned %s, expected bool or GateResult", spec.name, type(raw).__name__)
        return GateResult.deny(f"gate '{spec.name}' failed (system problem)"), "error"

    @staticmethod
    def _approval_key(spec: GateSpec, gctx: GateContext) -> dict[str, Any]:
        key: dict[str, Any] = {
            "session_id": gctx.request.session_id,
            "skill": gctx.skill.name if gctx.skill else None,
            "gate": spec.name,
        }
        if gctx.tool is not None:  # TOOL stage: the grant is for this tool (and these args)
            key["tool"] = gctx.tool.name
            key["args_digest"] = gctx.tool.args_digest if spec.scope == "call" else None
        return key

    async def _usable_grant(self, spec: GateSpec, gctx: GateContext) -> Approval | None:
        """The granted approval a `reevaluate` gate presents to its policy server: granted,
        in effect, unused (scope call), unexpired and not stale. Best effort: a store failure
        simply means no approval is presented (the gate then denies or re-asks)."""
        store = self.approvals or gctx.request.approvals
        if store is None:
            return None
        try:
            found = await store.find(**self._approval_key(spec, gctx))
        except Exception:
            log.exception("approval lookup failed for gate %s", spec.name)
            return None
        if found is None or found.state is not ApprovalState.GRANTED or found.consumed_at:
            return None
        if _stale_reason(found, gctx.skill.digest if gctx.skill else None) is not None:
            return None
        if found.effective_at is not None and found.effective_at > time.time():
            return None
        return found

    async def _ask(self, spec: GateSpec, gctx: GateContext, failed: GateResult) -> GateResult:
        store = self.approvals or gctx.request.approvals
        reason = failed.reason or f"gate '{spec.name}' denied"
        if store is None:
            return GateResult.deny(f"{reason} (approval required but no approval store configured)")
        req = gctx.request
        skill = gctx.skill.name if gctx.skill else None
        key = self._approval_key(spec, gctx)
        found: Approval | None = await store.find(**key)
        digest = gctx.skill.digest if gctx.skill else None
        cfg = self.approvals_config
        now = time.time()
        if found is not None:
            stale = _stale_reason(found, digest)
            if found.state is ApprovalState.GRANTED and found.consumed_at is not None:
                reason = f"{reason} (the earlier approval was already used; a new one is required)"
            elif found.state is ApprovalState.GRANTED and stale is None:
                if spec.reevaluate and gctx.approval is not None:
                    return failed  # the policy server saw this grant and still said no
                if found.effective_at is not None and found.effective_at > now:
                    return _scheduled(found)
                return _grant_result(spec, gctx, found.id)
            elif found.state is ApprovalState.GRANTED:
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
        if self.standing is not None and not spec.reevaluate:  # a re-evaluating gate decides itself
            standing = await self.standing.find_active(
                requester=req.principal.subject, gate=spec.name, skill=skill, now=now
            )
        call_details: dict[str, Any] | None = None
        if gctx.tool is not None:
            fields = self.approver_fields_for(gctx.tool)
            if fields:  # the args of the call that triggered this request, declared fields only
                call_details = approver_details(gctx.tool.args, fields)
        created = await store.request(
            **key,
            call_details=call_details,
            args=dict(gctx.tool.args) if gctx.tool is not None and spec.scope == "call" else None,
            reason=reason,
            requested_by=req.principal.subject,
            approvers=failed.approvers or spec.approvers or self.default_approvers,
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
                return _grant_result(spec, gctx, created.id)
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
            if (a.skill, a.gate, a.tool, a.args_digest)
            == (key["skill"], key["gate"], key.get("tool"), key.get("args_digest"))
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


def _grant_result(spec: GateSpec, gctx: GateContext, approval_id: str) -> GateResult:
    """ALLOW from a grant. At the TOOL stage with scope "call" the grant's id rides along so
    `evaluate_tool` can list it in `Decision.consume`."""
    if gctx.tool is not None and spec.scope == "call":
        return GateResult(Verdict.ALLOW, None, approval_id)
    return GateResult.allow()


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
