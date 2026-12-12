"""The `dogwood` gate type: config-declared gates that evaluate a Dogwood policy over the
append-only event history (docs/policy-dogwood.md).

    dogwood_gates:
      close_quota: { policy: demo/policies/close_quota.dw, scope: principal, on_deny: ask,
                     approvers: { min_level: manager } }

How a decision is made:

1. Under `HistoryStore.section(gate, scope key)` (Postgres: `pg_advisory_xact_lock`), the gate
   reads the scope's events inside the policy's horizon, replays them into a fresh
   `DogwoodAuthorizer`, then submits the current request as the decision event.
2. The verdict is stored with the request row in the same section, so concurrent calls see each
   other's decisions and cannot overrun a cap.
3. A deny names its determining policies (`determining_rules` are indexes into the policy file;
   their annotations come from the policy lowered to Cedar). The deny is approvable only when
   every determining forbid carries `@hollow_remediation("approval")`.
4. A granted approval is just another event (`Hollow::Action::"approval"`), appended before the
   fresh evaluation; the policy's own `unless temporal { formerly ... approval ... }` decides if
   it suffices. Hollow never overrides a deny.

The engine is two-valued. Any evaluator failure raises: the gate engine logs the cause and shows
hollow's fixed "failed (system problem)" wording, never the raw text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hollow.core.problems import model_reason
from hollow.core.types import (
    ApproverPolicy,
    GateContext,
    GateResult,
    GateSpec,
    OnDeny,
    RoleHierarchy,
    Stage,
)
from hollow.policy.history import (
    APPROVAL_ACTION,
    PRECONDITION_ACTION,
    SKILL_LOAD_ACTION,
    SKILL_ROUTE_ACTION,
    TAG_ACTION,
    HistoryRecorder,
    action_id,
    coerce,
    principal_of,
)
from hollow.store.history import HistoryEvent

if TYPE_CHECKING:
    from hollow.core.config import DogwoodGateConfig, HistoryConfig, HollowConfig
    from hollow.core.gates import GateRegistry

log = logging.getLogger(__name__)

NS = "Hollow"
USER_TYPE = f"{NS}::User"
RESOURCE = {"type": f"{NS}::Gateway", "id": "hollow"}
MAX_REASON_CHARS = 200

#: Annotation names (docs/policy-dogwood.md "Annotations").
ANN_REMEDIATION = "hollow_remediation"
ANN_APPROVERS = "hollow_approvers"
ANN_REASON = "hollow_reason"
REMEDIATIONS = ("approval",)

#: Fields of the synthetic actions. Anything else recorded on them is dropped on replay.
_APPROVAL_INPUT = ("gate", "tool", "scope")
_APPROVAL_OUTPUT = {"decided_by": "string", "decided_by_level": "string", "decided_by_rank": "long"}
_SYNTHETIC_INPUT: dict[str, dict[str, str]] = {
    APPROVAL_ACTION: dict.fromkeys(_APPROVAL_INPUT, "string"),
    SKILL_LOAD_ACTION: {"skill": "string"},
    SKILL_ROUTE_ACTION: {"skill": "string"},
    PRECONDITION_ACTION: {},
    TAG_ACTION: {"tag": "string", "tool": "string"},
}
_SYNTHETIC_OUTPUT: dict[str, dict[str, str]] = {APPROVAL_ACTION: _APPROVAL_OUTPUT}
SYNTHETIC_ACTIONS = frozenset(_SYNTHETIC_INPUT)

#: Dogwood's DEFAULT_EVENT_SCHEMA (guide 03-event-schema.md), restated so that `max_window` and
#: `max_horizon` can be put in front of it.
_DEFAULT_EVENTS = """\
decision event <A>::request {
    ...inputs(A),
    pin callerPrincipal: principalType(A) = principal,
    callerResource:    resourceType(A),
    requestId:         String,
    sessionId:         String,
}

event <A>::response {
    ...inputs(A),
    ...outputs(A),
    pin callerPrincipal: principalType(A) = principal,
    callerResource:    resourceType(A),
    requestId:         String,
    sessionId:         String,
}

event <A>::error {
    ...inputs(A),
    pin callerPrincipal: principalType(A) = principal,
    callerResource:    resourceType(A),
    requestId:         String,
    sessionId:         String,
}
"""
_ACTION_LITERAL = re.compile(r'Action::"((?:[^"\\]|\\.)*)"')
_WITHIN = re.compile(r"\bwithin\s+(\d+)\s*([smhd])\b")
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _dw() -> Any:
    try:
        import dogwood
    except ImportError as e:  # pragma: no cover - exercised only without the extra
        raise RuntimeError(
            "dogwood gates need the optional dependency: pip install 'hollow[dogwood]'"
        ) from e
    return dogwood


# -- schema ---------------------------------------------------------------------------------

_JSON_TYPE = {"string": "string", "long": "integer", "bool": "boolean"}


def _tool(
    name: str, in_fields: Mapping[str, str], out_fields: Mapping[str, str], tags: Sequence[str]
):
    props = {f: {"type": _JSON_TYPE[t]} for f, t in in_fields.items()}
    props["call_key"] = {"type": "string"}
    props.update({f"tag_{t}": {"type": "boolean"} for t in tags})
    required = ["call_key", *(f"tag_{t}" for t in tags)]
    outs = {f: {"type": _JSON_TYPE[t]} for f, t in out_fields.items()}
    outs["status"] = {"type": "integer"}
    return {
        "name": name,
        "description": name,
        "inputSchema": {"type": "object", "properties": props, "required": required},
        "outputSchema": {"type": "object", "properties": outs, "required": ["status"]},
    }


def action_schema(
    actions: Iterable[str],
    field_types: Callable[[str], Mapping[str, str]],
    tags: Sequence[str],
) -> str:
    """The Cedar action schema for `actions` (full tool names plus hollow's own), generated by
    `dogwood.mcp_to_cedar_schema` from a manifest and put in the `Hollow` namespace.

    Every action's `context.input` carries its declared fields (optional), `call_key` (the args
    digest) and one Bool `tag_<name>` per declared tag, always present; `context.output.status`
    is 0 on a response."""
    manifest = []
    for a in sorted(set(actions)):
        if a in _SYNTHETIC_INPUT:
            ins, outs = _SYNTHETIC_INPUT[a], _SYNTHETIC_OUTPUT.get(a, {})
        else:
            ins, outs = field_types(a), {}
        manifest.append(_tool(a, ins, outs, tags))
    text = _dw().mcp_to_cedar_schema(manifest)
    return text.replace("namespace Drupe", f"namespace {NS}", 1)


def event_schema(window_s: int, horizon_s: int) -> str:
    return f"max_window = {window_s}s\nmax_horizon = {horizon_s}s\n\n{_DEFAULT_EVENTS}"


# -- compiled policy ------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    """One policy of the file, in file order (`determining_rules` index into this)."""

    index: int
    id: str
    effect: str
    remediation: str | None = None
    approvers: ApproverPolicy | None = None
    reason: str | None = None


def parse_approvers(text: str, levels: Sequence[str]) -> ApproverPolicy:
    """`@hollow_approvers("manager")`, `("role:release-manager")`, `("director, role:dba")`:
    bare words are job levels (the lowest that may approve), `role:` words are functional roles.
    As for gate config, a principal qualifies with ANY listed role OR the level."""
    roles: list[str] = []
    level: str | None = None
    for tok in (t.strip() for t in text.split(",") if t.strip()):
        if tok.startswith("role:"):
            roles.append(tok[5:].strip())
        elif tok in levels:
            level = tok if level is None or levels.index(tok) < levels.index(level) else level
        else:
            raise ValueError(f"{tok!r} is neither a level ({', '.join(levels)}) nor role:<name>")
    if not roles and level is None:
        raise ValueError("names nobody")
    return ApproverPolicy(frozenset(roles), level)


def merge_approvers(
    rules: Sequence[Rule], fallback: ApproverPolicy, levels: Sequence[str]
) -> ApproverPolicy:
    """Who may approve a denial several forbids decided together. A rule without its own
    `@hollow_approvers` uses the gate's. The result is never weaker than any of them: the
    highest `min_level`; roles only when every rule that names roles agrees on one."""
    pols = [r.approvers or fallback for r in rules] or [fallback]
    ranks = [levels.index(p.min_level) for p in pols if p.min_level in levels]
    level = levels[max(ranks)] if ranks else None
    role_sets = [p.roles for p in pols if p.roles]
    roles = frozenset.intersection(*role_sets) if role_sets else frozenset()
    if role_sets and not roles and level is None:
        level = levels[-1]  # conflicting role-only rules: fail safe to the top level
    return ApproverPolicy(roles, level, all(p.allow_self for p in pols))


class CompiledPolicy:
    """A validated `.dw` file: its rules (with annotations), the actions it names, its events
    schema, and a way to build authorizers over the action set of one evaluation."""

    def __init__(
        self,
        name: str,
        source: str,
        *,
        history: HistoryConfig,
        field_types: Callable[[str], Mapping[str, str]],
        known_actions: Iterable[str] = (),
        levels: Sequence[str] = (),
    ):
        self.name = name
        self.source = source
        self.field_types = field_types
        self.tags: tuple[str, ...] = tuple(history.tags)
        self.events = event_schema(history.window_s, history.horizon_s)
        self.literal_actions = frozenset(
            m.encode().decode("unicode_escape") for m in _ACTION_LITERAL.findall(source)
        )
        self.base_actions = frozenset(known_actions) | self.literal_actions | SYNTHETIC_ACTIONS
        self.longest_window_s = max(
            (int(n) * _UNIT[u] for n, u in _WITHIN.findall(source)), default=0
        )
        dw = _dw()
        self._schema = lru_cache(maxsize=32)(self._schema_for)
        try:
            report = dw.validate(source, self._schema(self.base_actions), self.events)
        except dw.DogwoodError as e:  # a syntax error raises instead of reporting
            raise ValueError(
                f"dogwood policy for gate {name!r} is invalid: {e.diagnostic['message']}"
            ) from None
        if not report["passed"]:
            msgs = "; ".join(e["message"] for e in report["errors"][:5])
            raise ValueError(f"dogwood policy for gate {name!r} is invalid: {msgs}")
        self.rules = self._rules(dw, levels)

    def _schema_for(self, actions: frozenset[str]) -> str:
        return action_schema(actions, self.field_types, self.tags)

    def schema(self, actions: Iterable[str]) -> str:
        return self._schema(frozenset(actions) | self.base_actions)

    def authorizer(self, actions: Iterable[str]) -> Any:
        return _dw().DogwoodAuthorizer(self.source, self.schema(actions), self.events)

    def _rules(self, dw: Any, levels: Sequence[str]) -> tuple[Rule, ...]:
        """Read each policy's annotations from the policy lowered to Cedar: Dogwood's decisions
        name policies by index (`determining_rules`), the lowered Cedar keeps their order and
        annotations, and cedarpy turns that into JSON."""
        try:
            import cedarpy
        except ImportError as e:  # pragma: no cover
            raise RuntimeError(
                "dogwood gates also need cedarpy: pip install 'hollow[dogwood]'"
            ) from e
        lowered = dw.lower(self.source, self._schema(self.base_actions), self.events)
        parsed = json.loads(cedarpy.policies_to_json_str(lowered["cedar_policies"]))[
            "staticPolicies"
        ]
        count = dw.check_parse(self.source, self.events)["policy_count"]
        ordered = sorted(parsed.items(), key=lambda kv: int(kv[0].removeprefix("policy")))
        if len(ordered) != count:
            raise ValueError(f"dogwood policy for gate {self.name!r}: could not map its policies")
        out = []
        for i, (_, p) in enumerate(ordered):
            ann = p.get("annotations") or {}
            rid = ann.get("id") or f"policy{i}"
            where = f"gate {self.name!r}, policy {rid!r}"
            rem = ann.get(ANN_REMEDIATION)
            if rem is not None:
                if p["effect"] != "forbid":
                    raise ValueError(f"{where}: @{ANN_REMEDIATION} belongs on a forbid")
                if rem not in REMEDIATIONS:
                    raise ValueError(
                        f"{where}: @{ANN_REMEDIATION}({rem!r}) is not one of {list(REMEDIATIONS)}"
                    )
            appr = None
            if ANN_APPROVERS in ann:
                if rem is None:
                    raise ValueError(f"{where}: @{ANN_APPROVERS} needs @{ANN_REMEDIATION}")
                try:
                    appr = parse_approvers(ann[ANN_APPROVERS], levels)
                except ValueError as e:
                    raise ValueError(f"{where}: @{ANN_APPROVERS}: {e}") from None
            out.append(Rule(i, rid, p["effect"], rem, appr, ann.get(ANN_REASON)))
        return tuple(out)


# -- history -> Dogwood events ----------------------------------------------------------------


def _now(ts: int) -> dict[str, Any]:
    iso = datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"__extn": {"fn": "datetime", "arg": iso}}


def _record(
    ev: HistoryEvent,
    field_types: Callable[[str], Mapping[str, str]],
    tags: Sequence[str],
    *,
    outputs: bool = False,
) -> dict[str, Any]:
    """`context.input` (or, with `outputs`, the output half) of one stored event, restricted to
    what the schema declares: stored values that no longer fit are dropped, never guessed."""
    if outputs:
        decl = _SYNTHETIC_OUTPUT.get(ev.action, {})
    elif ev.action in _SYNTHETIC_INPUT:
        decl = _SYNTHETIC_INPUT[ev.action]
    else:
        decl = field_types(action_id(ev.action))
    keep = {k: coerce(ev.fields[k], t) for k, t in decl.items() if k in ev.fields}
    rec = {k: v for k, v in keep.items() if v is not None}
    if not outputs:
        rec["call_key"] = ev.call_key
        rec.update({f"tag_{t}": t in ev.tags for t in tags})
    return rec


def dw_events(
    ev: HistoryEvent,
    last_ts: int,
    field_types: Callable[[str], Mapping[str, str]],
    tags: Sequence[str],
) -> tuple[list[dict[str, Any]], int]:
    """A stored event as Dogwood event(s) plus the (non-decreasing) timestamp used.

    * a request hollow allowed is a `request`; one it denied is replayed as an `error`, so a
      refused attempt is never counted as an attempt that went ahead;
    * a `response` that carries tags is followed, at the same timestamp, by one `tag` response
      per tag (that is how a policy asks "was anything secret read in this session");
    * the timestamp is the server's, clamped so replayed time never runs backwards."""
    ts = max(last_ts, int(ev.ts))
    kind = ev.kind
    if kind == "request" and ev.status != "allowed":
        kind = "error"
    inp = _record(ev, field_types, tags)
    ctx: dict[str, Any] = {"input": inp, "system": {"now": _now(ts)}}
    logged: dict[str, Any] = {"input": inp}
    if kind == "response":
        out = {**_record(ev, field_types, tags, outputs=True), "status": 0}
        ctx["output"], logged["output"] = out, out
    base = {
        "action": f"{NS}::Action::{action_id(ev.action)}",
        "timestamp": ts,
        "principal": {"type": USER_TYPE, "id": ev.principal},
        "resource": RESOURCE,
    }
    events = [{**base, "kind": kind, "context": ctx, "logged": logged}]
    if kind == "response":
        for tag in ev.tags:
            tin = {
                "tag": tag,
                "tool": ev.tool or ev.action,
                "call_key": ev.call_key,
                **{f"tag_{t}": False for t in tags},
            }
            tout = {"status": 0}
            events.append(
                {
                    **base,
                    "action": f"{NS}::Action::{TAG_ACTION}",
                    "kind": "response",
                    "context": {"input": tin, "output": tout, "system": {"now": _now(ts)}},
                    "logged": {"input": tin, "output": tout},
                }
            )
    return events, ts


# -- the runtime ------------------------------------------------------------------------------


class DogwoodRuntime:
    """One gate: its policy, its config, the recorder (bound by the host) and the evaluation."""

    def __init__(
        self,
        name: str,
        cfg: DogwoodGateConfig,
        policy: CompiledPolicy,
        history: HistoryConfig,
        hierarchy: RoleHierarchy,
        default_approvers: ApproverPolicy,
    ):
        self.name, self.cfg, self.policy, self.history = name, cfg, policy, history
        self.hierarchy = hierarchy
        self.approvers = cfg.approvers.to_policy() if cfg.approvers else default_approvers
        self.recorder: HistoryRecorder | None = None

    def bind(self, recorder: HistoryRecorder | None) -> None:
        self.recorder = recorder

    # -- the current request as an event --------------------------------------------------

    def _subject(self, gctx: GateContext, rec: HistoryRecorder) -> HistoryEvent:
        ctx = gctx.request
        if gctx.tool is not None:
            return rec.request_event(ctx, gctx.tool, status="denied", gate=self.name)
        skill = gctx.skill.name if gctx.skill else None
        action = {
            Stage.LOAD: SKILL_LOAD_ACTION,
            Stage.ROUTE: SKILL_ROUTE_ACTION,
        }.get(gctx.stage, PRECONDITION_ACTION)
        return rec.event(
            ctx,
            action=action,
            kind="request",
            status="denied",
            gate=self.name,
            fields={"skill": skill} if skill and action != PRECONDITION_ACTION else {},
        )

    def _decide(
        self, history: list[HistoryEvent], current: HistoryEvent, rec: HistoryRecorder
    ) -> dict[str, Any]:
        """Replay then decide. Synchronous and self-contained (a fresh authorizer per call), so
        it runs in a worker thread and the gate timeout can abandon it."""
        actions = {action_id(e.action) for e in history} | {action_id(current.action)}
        auth = self.policy.authorizer(actions)
        ftypes, tags = rec.field_types_for_id, self.policy.tags
        last = 0
        for e in history:
            evs, last = dw_events(e, last, ftypes, tags)
            for dwe in evs:
                auth.is_authorized(dwe)
        evs, _ = dw_events(replace(current, status="allowed"), last, ftypes, tags)
        return auth.is_authorized(evs[0])

    async def evaluate(self, gctx: GateContext) -> GateResult:
        rec = self.recorder
        if rec is None:
            raise RuntimeError(f"dogwood gate {self.name!r} has no history store bound")
        ctx = gctx.request
        principal = principal_of(ctx)
        scope = (
            {"principal": principal}
            if self.cfg.scope == "principal"
            else {"principal": principal, "session_id": ctx.session_id}
        )
        scope_key = (
            principal if self.cfg.scope == "principal" else f"{principal}\x1f{ctx.session_id}"
        )
        async with rec.store.section(self.name, scope_key) as tx:
            if gctx.approval is not None:  # the grant becomes a fact before the fresh evaluation
                ev = rec.approval_event(gctx.approval, decided_by_level=None, rank=-1)
                await tx.append(ev, dedupe_key=f"approval:{gctx.approval.id}")
            current = self._subject(gctx, rec)
            since = current.ts - self.history.horizon_s
            events = await tx.query(
                **scope, gate=self.name, since_ts=since, limit=self.history.max_replay_events + 1
            )
            if len(events) > self.history.max_replay_events:
                raise RuntimeError(f"gate {self.name!r}: history window exceeds max_replay_events")
            decision = await asyncio.to_thread(self._decide, events, current, rec)
            allowed = bool(decision["allowed"])
            await tx.append(replace(current, status="allowed" if allowed else "denied"))
        if decision["errors"]:  # a Cedar evaluation error skips a policy: never trust that
            raise RuntimeError(
                f"gate {self.name!r}: policy evaluation errors: {decision['errors']}"
            )
        if allowed:
            return GateResult.allow()
        return self._denial(decision, reevaluated=gctx.approval is not None)

    def _denial(self, decision: Mapping[str, Any], *, reevaluated: bool) -> GateResult:
        rules = [self.policy.rules[i] for i in decision["determining_rules"]]
        if rules:
            approvable = all(r.remediation == "approval" for r in rules)
        else:  # default deny: no permit matched
            approvable = self.cfg.requestable_by_default
        if reevaluated:  # the grant was an input and the policy still said no: final
            approvable = False
        text = next((r.reason for r in rules if r.reason), None)
        reason = model_reason(
            text or self.cfg.message or f"the policy '{self.name}' does not allow this now",
            MAX_REASON_CHARS,
        )
        ext = {"policy": self.name, "rules": [r.id for r in rules]}
        approvers = (
            merge_approvers(rules, self.approvers, self.hierarchy.levels) if approvable else None
        )
        return GateResult.deny(reason, extensions=ext, approvable=approvable, approvers=approvers)


def make_predicate(runtime: DogwoodRuntime) -> Callable[[GateContext], Any]:
    async def dogwood_gate(gctx: GateContext) -> GateResult:
        return await runtime.evaluate(gctx)

    dogwood_gate.dogwood = True  # type: ignore[attr-defined]
    dogwood_gate.runtime = runtime  # type: ignore[attr-defined]
    dogwood_gate.__name__ = runtime.name
    return dogwood_gate


def _known_actions(config: HollowConfig) -> set[str]:
    """Literal tool names the operator's config mentions (globs cannot be listed; a tool a policy
    names is picked up from the policy text, any other is added when its event is replayed)."""
    from hollow.core.profile import ToolNaming

    names = {p for p in config.history.record_fields if not _is_glob(p)}
    names |= {p for p in config.tool_gates if not _is_glob(p)}
    naming = ToolNaming("mcp__{server}__{tool}")
    for s in config.mcp_servers:
        names |= {naming.full(s.name, t) for t in s.tool_gates if not _is_glob(t)}
    return {action_id(n) for n in names}


def _is_glob(s: str) -> bool:
    return any(c in s for c in "*?[")


def register_dogwood_gates(
    registry: GateRegistry,
    config: HollowConfig,
    *,
    field_types: Callable[[str], Mapping[str, str]] | None = None,
) -> list[GateSpec]:
    """Register every `dogwood_gates` entry. Every policy is read and validated NOW (a bad file,
    an unknown annotation or a window over `history.max_window` refuses to start). Re-registering
    replaces earlier dogwood gates; a clash with another gate type refuses to start."""
    hist = config.history
    levels = list(config.rbac.levels)
    hierarchy = config.rbac.hierarchy()
    default_approvers = config.rbac.default_approvers.to_policy()
    probe = HistoryRecorder(_NullStore(), hist, harness="-")  # type: ignore[arg-type]
    ftypes = field_types or probe.field_types_for_id
    known = _known_actions(config)
    out = []
    for name, g in config.dogwood_gates.items():
        existing = registry.get(name)
        if existing is not None and not getattr(existing.predicate, "dogwood", False):
            raise ValueError(f"dogwood_gates[{name!r}] clashes with a registered gate of that name")
        path = Path(g.policy)
        try:
            source = path.read_text()
        except OSError as e:
            raise ValueError(
                f"dogwood_gates[{name!r}]: cannot read policy {g.policy!r} ({e})"
            ) from e
        policy = CompiledPolicy(
            name, source, history=hist, field_types=ftypes, known_actions=known, levels=levels
        )
        if policy.longest_window_s > hist.horizon_s:  # belt and braces next to the validator
            raise ValueError(f"dogwood_gates[{name!r}]: a window exceeds history.max_horizon")
        runtime = DogwoodRuntime(name, g, policy, hist, hierarchy, default_approvers)
        spec = GateSpec(
            name=name,
            predicate=make_predicate(runtime),
            on_deny=OnDeny(g.on_deny),
            message=g.message,
            description=g.description or f"Dogwood policy {path.name} over the {g.scope} history",
            approvers=g.approvers.to_policy() if g.approvers else None,
            scope=g.approval_scope,
            reevaluate=True,
        )
        registry.register(spec, replace=existing is not None)
        out.append(spec)
    return out


def bind_history(registry: GateRegistry, recorder: HistoryRecorder | None) -> int:
    """Give every registered dogwood gate its recorder (the host does this once the stores
    exist). Returns how many gates were bound."""
    n = 0
    for name in registry.names():
        spec = registry.get(name)
        rt = getattr(spec.predicate, "runtime", None) if spec else None
        if isinstance(rt, DogwoodRuntime):
            rt.bind(recorder)
            n += 1
    return n


class _NullStore:
    """Placeholder store for the schema-only recorder used at registration."""


__all__ = [
    "ANN_APPROVERS",
    "ANN_REASON",
    "ANN_REMEDIATION",
    "CompiledPolicy",
    "DogwoodRuntime",
    "Rule",
    "bind_history",
    "dw_events",
    "register_dogwood_gates",
]
