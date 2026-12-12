"""The `authzen` gate type: config-declared gates that ask an AuthZEN PDP.

    policy:  { pdps: { cedar-demo: { url: http://localhost:8302 } } }
    authzen_gates:
      ticket_policy: { pdp: cedar-demo, on_deny: ask, approvers: { min_level: manager } }

Response mapping (AuthZEN 1.0 + ARAP draft 1):

* `decision: true`                                  -> ALLOW
* `decision: false`, `context.access_request` valid -> a denial the PDP says can be requested.
  With the gate on `on_deny: ask` hollow opens its own approval (PENDING); otherwise DENY.
* `decision: false` otherwise                       -> DENY, never approvable
* PDP down / slow / malformed answer                -> the engine's fail-closed system-problem
  wording (this module raises; the engine logs the cause and never shows it)

After an approver grants, the engine hands the grant to the next evaluation
(`GateContext.approval`);
it is sent to the PDP at `context.approval` and the PDP decides afresh (ARAP re-evaluation).
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any

import httpx

from hollow.core.problems import model_reason
from hollow.core.types import (
    Approval,
    GateContext,
    GateResult,
    GateSpec,
    ToolCall,
)
from hollow.policy import approval as approval_mod
from hollow.policy.client import PdpClient
from hollow.policy.mapping import MappingError, PdpRequest, argument_fields, build_request

if TYPE_CHECKING:
    from hollow.core.config import AuthzenGateConfig, AuthzenMappingConfig, HollowConfig
    from hollow.core.gates import GateRegistry

log = logging.getLogger(__name__)

MAX_REASON_CHARS = 200
_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")

#: ARAP "Re-evaluation Denial Reason" defaults (registry in the profile) -> next action.
_REEVAL_DEFAULT = {
    "approval_expired": "request",
    "out_of_scope": "request",
    "grant_pending": "retry",
    "policy_denied": "none",
    "approval_unverifiable": "none",
}
#: Fixed hollow wording for machine-readable reason codes. Free text from the PDP is only used
#: when it arrives in an explicit user-facing member (`reason_user`, `display.description`).
_CODE_TEXT = {
    "approval_required": "this needs approval",
    "approval_expired": "the earlier approval is no longer valid",
    "out_of_scope": "the earlier approval does not cover this request",
    "grant_pending": "the approved access is not in place yet",
    "policy_denied": "current policy does not allow it, even with approval",
    "approval_unverifiable": "the approval could not be verified",
}


# -- mapping table --------------------------------------------------------------------------


class MappingTable:
    """Operator mappings for tool calls: server tables (globs over bare tool names) and the
    top-level one (globs over full names), the same lookup as `approver_fields`."""

    def __init__(
        self,
        top: Mapping[str, AuthzenMappingConfig],
        servers: Mapping[str, Mapping[str, AuthzenMappingConfig]],
    ):
        self.top = dict(top)
        self.servers = {k: dict(v) for k, v in servers.items()}

    @classmethod
    def from_config(cls, config: HollowConfig) -> MappingTable:
        return cls(
            config.authzen_mappings,
            {s.name: s.authzen_mappings for s in config.mcp_servers if s.authzen_mappings},
        )

    def entry_for(self, call: ToolCall) -> AuthzenMappingConfig | None:
        """First matching entry in config order (list the most specific pattern first)."""
        if call.server and call.server in self.servers:
            prefix = f"mcp__{call.server}__"
            bare = call.name[len(prefix) :] if call.name.startswith(prefix) else call.name
            table: Mapping[str, AuthzenMappingConfig] = self.servers[call.server]
            subject = bare
        else:
            table, subject = self.top, call.name
        for pat, entry in table.items():
            if fnmatchcase(subject, pat):
                return entry
        return None

    def mapping_for(self, call: ToolCall) -> dict[str, Any] | None:
        e = self.entry_for(call)
        return e.mapping if e is not None else None

    def approver_fields_for(self, call: ToolCall) -> tuple[str, ...]:
        """Arguments approvers also see, for entries that opted in (`approvers_see_mapped_args`).
        Plugged into `GateEngine.approver_field_sources`."""
        e = self.entry_for(call)
        if e is None or not e.approvers_see_mapped_args:
            return ()
        return argument_fields(e.mapping)


# -- response mapping -----------------------------------------------------------------------


def _parse_time(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).timestamp()
    except ValueError:
        return None


def _requestable(context: Mapping[str, Any], now: float) -> Mapping[str, Any] | None:
    """`context.access_request` when it is a live requestable-denial hint. ARAP: the hint
    carries a REQUIRED `expires_at`; a missing, malformed or past one means do not request."""
    ar = context.get("access_request")
    if not isinstance(ar, Mapping):
        return None
    expires = _parse_time(ar.get("expires_at"))
    if expires is None or expires <= now:
        return None
    return ar


def _text(value: Any) -> str | None:
    """A user-facing string from a plain string or a status-code keyed object (AuthZEN's
    `reason_user: {"403": "..."}` example)."""
    if isinstance(value, Mapping):
        value = next((v for v in value.values() if isinstance(v, str) and v.strip()), None)
    return value if isinstance(value, str) and value.strip() else None


def _safe_code(value: Any) -> str | None:
    return value if isinstance(value, str) and _CODE.match(value) else None


def describe_denial(
    decision: Mapping[str, Any],
    *,
    pdp: str,
    reevaluated: bool,
    default_requestable: bool = False,
    now: float | None = None,
) -> tuple[GateResult, str]:
    """One `decision: false` -> (DENY result, next action: request|retry|none)."""
    now = time.time() if now is None else now
    ctx: Mapping[str, Any] = decision.get("context") or {}
    code = _safe_code(ctx.get("reason"))
    ar = _requestable(ctx, now)
    # The PDP says whether a denial can be requested; only when it says nothing (no
    # access_request) does the gate's config decide.
    can_request = ar is not None or default_requestable
    action = "request" if can_request else "none"
    if reevaluated:  # ARAP "Handle a Re-evaluation Denial"
        na = ctx.get("next_action")
        if na not in ("request", "retry", "none"):
            na = _REEVAL_DEFAULT.get(code or "")
        if na is None:
            na = "request" if can_request else "none"
        action = "none" if na == "request" and not can_request else na
    text = _text(ctx.get("reason_user"))
    if text is None and ar is not None and isinstance(ar.get("display"), Mapping):
        text = _text(ar["display"].get("description"))
    if text is None and code in _CODE_TEXT:
        text = _CODE_TEXT[code]
    reason = model_reason(text or "denied by the policy server", MAX_REASON_CHARS)
    ext: dict[str, Any] = {"pdp": pdp}
    if code:
        ext["reason_code"] = code
    eid = _safe_code(ctx.get("evaluation_id"))
    if eid:
        ext["evaluation_id"] = eid
    if action == "retry":
        ext["retryable"] = True
        retry_after = ctx.get("retry_after")
        if isinstance(retry_after, int) and not isinstance(retry_after, bool) and retry_after > 0:
            ext["retry_after_s"] = retry_after
    return (
        GateResult.deny(reason, extensions=ext, approvable=action == "request"),
        action,
    )


def interpret(
    decisions: Sequence[Mapping[str, Any]],
    *,
    pdp: str,
    reevaluated: bool,
    default_requestable: bool = False,
) -> GateResult:
    """AuthZEN decision(s) -> GateResult. Every decision must permit. When some deny, the call is
    approvable only if every denial is a requestable one."""
    denied = [d for d in decisions if not d["decision"]]
    if not denied:
        return GateResult.allow()
    described = [
        describe_denial(
            d, pdp=pdp, reevaluated=reevaluated, default_requestable=default_requestable
        )
        for d in denied
    ]
    first = described[0][0]
    if all(a == "request" for _, a in described):
        return first
    if first.approvable:  # mixed: not everything can be requested, so nothing can
        first = GateResult.deny(
            first.reason or "denied by the policy server",
            extensions=first.problem_extensions,
            approvable=False,
        )
    return first


# -- the gate -------------------------------------------------------------------------------


def make_predicate(
    name: str,
    cfg: AuthzenGateConfig,
    client: PdpClient,
    table: MappingTable,
    *,
    approval_key_env: str | None,
) -> Callable[[GateContext], Any]:
    async def authzen_gate(gctx: GateContext) -> GateResult:
        mapping = table.mapping_for(gctx.tool) if gctx.tool is not None else None
        try:
            req = build_request(
                gctx,
                mapping,
                subject_attributes=cfg.subject_attributes,
                send_client_hints=cfg.client_hints,
            )
        except MappingError as e:
            # Operator expression text and hollow wording only; never request data.
            return GateResult.deny(f"policy could not be asked: {e}", approvable=False)
        key = os.environ.get(approval_key_env or "") if approval_key_env else None
        rid = gctx.request.request_id
        decisions = await _ask_pdp(client, req, gctx.approval, key, rid, cfg.scope)
        return interpret(
            decisions,
            pdp=client.name,
            reevaluated=gctx.approval is not None,
            default_requestable=cfg.requestable_by_default,
        )

    authzen_gate.authzen = True  # type: ignore[attr-defined]
    authzen_gate.__name__ = name
    return authzen_gate


async def _ask_pdp(
    client: PdpClient,
    req: PdpRequest,
    approval: Approval | None,
    key: str | None,
    request_id: str | None,
    scope: str = "call",
) -> list[dict[str, Any]]:
    def with_approval(entries: list[dict[str, Any]]) -> dict[str, Any]:
        assert approval is not None
        facts = {
            "decided_by": approval.decided_by,
            "requested_by": approval.requested_by,
            "scope": scope,
            "approver_min_level": approval.approvers.min_level,
            "approver_roles": sorted(approval.approvers.roles),
        }
        return approval_mod.approval_object(
            approval.id,
            approval.expires_at,
            entries,
            key=key,
            audience=client.name,
            facts={k: v for k, v in facts.items() if v is not None},
        )

    if not req.batch:
        body = req.body
        if approval is not None:
            body = {**body, "context": {**body["context"], "approval": with_approval([body])}}
        return [await client.evaluate(body, request_id)]
    entries = req.entries()
    body = req.body
    if approval is not None:
        body = {
            **body,
            "context": {**body.get("context", {}), "approval": with_approval(entries)},
        }
    many = await client.evaluate_many(body, entries, request_id)
    if many is not None:
        return many
    # COAZ-MCP: a PDP without the Evaluations API gets one Access Evaluation per entry.
    out = []
    for e in entries:
        single = e
        if approval is not None:
            single = {**e, "context": {**(e.get("context") or {}), "approval": with_approval([e])}}
        out.append(await client.evaluate(single, request_id))
    return out


def register_authzen_gates(
    registry: GateRegistry,
    config: HollowConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[GateSpec]:
    """Register every `authzen_gates` entry. Re-registering replaces earlier authzen gates
    (hosts built twice in one process); a clash with a Python gate of the same name refuses to
    start, so one never silently shadows the other."""
    from hollow.core.types import OnDeny

    table = MappingTable.from_config(config)
    clients = {
        n: PdpClient(n, p.url, p.timeout_s, p.discovery, p.bearer_env, transport)
        for n, p in config.policy.pdps.items()
    }
    out = []
    for name, g in config.authzen_gates.items():
        existing = registry.get(name)
        if existing is not None and not getattr(existing.predicate, "authzen", False):
            raise ValueError(f"authzen_gates[{name!r}] clashes with a registered gate of that name")
        pdp = config.policy.pdps[g.pdp]
        spec = GateSpec(
            name=name,
            predicate=make_predicate(
                name, g, clients[g.pdp], table, approval_key_env=pdp.approval_key_env
            ),
            on_deny=OnDeny(g.on_deny),
            message=g.message,
            description=g.description or f"Asks AuthZEN PDP '{g.pdp}'",
            approvers=g.approvers.to_policy() if g.approvers else None,
            scope=g.scope,
            reevaluate=True,
        )
        registry.register(spec, replace=existing is not None)
        out.append(spec)
    return out


def install_approver_fields(engine: Any, config: HollowConfig) -> None:
    """Let operator mappings that opt in (`approvers_see_mapped_args`) feed what approvers see."""
    table = MappingTable.from_config(config)
    engine.approver_field_sources.append(table.approver_fields_for)
