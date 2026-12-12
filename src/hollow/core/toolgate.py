"""TOOL-stage helpers shared by both enforcement points (docs/wave4.md section 3): the gateway's
`_on_call_tool` and the harness `PreToolUse` hook. Pure functions over a `Decision`."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from fnmatch import fnmatchcase
from typing import Any

from hollow.core import problems as P
from hollow.core.jcs import canonical
from hollow.core.types import (
    CapabilityLedger,
    Decision,
    Problem,
    SkillManifest,
    ToolCall,
    Verdict,
)

MAX_TOOL_ARGS_CHARS = 4000


def args_digest(args: Mapping[str, Any] | None) -> str:
    """sha256 of the RFC 8785 (JCS) canonical JSON args: an INDEX for the approval a `call`-scope
    grant is pinned to. The grant itself stores the full arguments and consume compares those
    (`GateEngine.consume`), so a digest collision cannot authorize a different call."""
    return hashlib.sha256(canonical(_jsonable(args or {})).encode()).hexdigest()


def _jsonable(v: Any) -> Any:
    """Make tool args JSON-like for canonicalization (unknown objects become their str)."""
    if isinstance(v, Mapping):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, list | tuple):
        return [_jsonable(x) for x in v]
    if v is None or isinstance(v, str | int | float | bool | Decimal):
        return v
    return str(v)


MAX_DETAIL_VALUE_CHARS = 500
MAX_DETAILS_CHARS = 2000


def approver_details(args: Mapping[str, Any] | None, fields: Sequence[str]) -> dict[str, Any]:
    """The operator-declared argument fields approvers see, extracted from the real call args.

    Top-level keys only (no nested paths). Values are made JSON-safe; a value whose JSON is over
    MAX_DETAIL_VALUE_CHARS is replaced by its truncated JSON text plus a note, and once the
    whole mapping would pass MAX_DETAILS_CHARS the remaining fields are dropped with a marker.
    Fields the operator did not declare are never included. A declared field the call did not
    pass is simply absent."""
    out: dict[str, Any] = {}
    used = 0
    for name in dict.fromkeys(fields):
        if not args or name not in args:
            continue
        try:
            text = json.dumps(args[name], default=str, sort_keys=True)
            value: Any = json.loads(text)
        except (TypeError, ValueError):
            text = repr(args[name])
            value = text
        if len(text) > MAX_DETAIL_VALUE_CHARS:
            value = f"{text[:MAX_DETAIL_VALUE_CHARS]}... (truncated, {len(text)} characters)"
            text = value
        used += len(name) + len(text)
        if used > MAX_DETAILS_CHARS:
            out["_truncated"] = "further declared fields omitted (too large)"
            break
        out[name] = value
    return out


def skill_for_tool(
    ledger: CapabilityLedger, visible: Mapping[str, SkillManifest], full: str
) -> SkillManifest | None:
    """The loaded skill whose rules apply to a tool call: one that unlocks the tool (its
    `allowed-tools`), preferring one that declares `hollow-tool-requires` for it. None when no
    loaded skill maps the tool; operator gates still apply then."""
    first: SkillManifest | None = None
    for name, patterns in ledger.unlocked_by().items():
        if not any(fnmatchcase(full, p.partition("(")[0].strip()) for p in patterns):
            continue
        m = visible.get(name)
        if m is None:
            continue
        if any(fnmatchcase(full, t) for t in m.tool_requires):
            return m
        first = first or m
    return first


def approval_events(d: Decision, call: ToolCall) -> list[dict[str, Any]]:
    """`approval_requested` payloads for the pending outcomes of a TOOL decision.

    `tool_args` are the raw arguments. They exist ONLY in this event, which lands in the
    owner-only event log (like the `user_prompt` event) so the summarizer can describe the
    intended call; they are never stored on the approval. Approvers see only the operator-declared
    `approver_fields` (`approver_details`, stored as `Approval.call_details`) and the
    requester's summary."""
    try:
        raw = json.dumps(call.args, default=str, sort_keys=True)
    except (TypeError, ValueError):
        raw = repr(call.args)
    args: Any = dict(call.args)
    if len(raw) > MAX_TOOL_ARGS_CHARS:
        args = {"_truncated": raw[:MAX_TOOL_ARGS_CHARS]}
    out = []
    for o in d.outcomes:
        if o.result.verdict is Verdict.PENDING:
            p = o.problem.to_dict() if o.problem else {}
            out.append(
                {
                    "approval_id": o.result.approval_id,
                    "skill": d.skill,
                    "gate": o.gate,
                    "reason": o.result.reason,
                    "tool": call.name,
                    "scope": p.get("scope"),
                    "tool_args": args,
                    **({"problem": p} if p else {}),
                }
            )
    return out


def refusal(tool: str, d: Decision) -> tuple[str, Problem | None]:
    """What the model reads when a TOOL-stage gate refuses a call, and the problem. Pending:
    tell the user and stop (like a pending LOAD gate); the session resumes by itself when it
    is decided."""
    prob = d.problem()
    reasons = P.model_reasons(d.reasons, "a gate denied it")
    head = P.model_headline(prob) if prob else f"BLOCKED (cannot be approved): {reasons}."
    if d.verdict is Verdict.PENDING:
        tail = (
            f" Tool '{tool}' will be available once it is approved. Tell the user it is waiting "
            "for approval and who can approve it, then stop; the session continues "
            "automatically when it is decided. Do not retry it or work around it."
        )
    elif prob is not None and prob.extensions.get("can_rerequest") is not None:
        can = bool(prob.extensions.get("can_rerequest"))
        advice = (
            "You may suggest they use 'Request again' (optionally with a justification)."
            if can
            else "Re-requesting isn't available right now (cooldown or limit reached)."
        )
        tail = (
            f" Tool '{tool}' was rejected by an approver. Tell the user and do not retry it. "
            f"{advice}"
        )
    elif d.halt:
        tail = (
            f" Tool '{tool}' failed a required gate. Tell the user it was blocked, why, and "
            "what they can do instead; do not suggest asking anyone to approve it."
        )
    else:
        tail = (
            f" Tool '{tool}' was denied by a gate. Tell the user it was blocked and what they "
            "can do instead; do not suggest asking anyone to approve it."
        )
    text = head + tail
    return (P.with_problem(text, prob) if prob else text), prob
