"""TOOL-stage helpers shared by both enforcement points (docs/wave4.md section 3): the gateway's
`_on_call_tool` and the harness `PreToolUse` hook. Pure functions over a `Decision`."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from fnmatch import fnmatchcase
from typing import Any

from hollow.core import problems as P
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
    """sha256 of the canonical JSON args (the key a `call`-scope approval is pinned to)."""
    canon = json.dumps(args or {}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canon.encode()).hexdigest()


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
    intended call; they are never stored on the approval nor shown to approvers."""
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
    reasons = "; ".join(r.rstrip(".") for r in d.reasons) or "a gate denied it"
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
