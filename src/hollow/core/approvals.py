"""In-memory ApprovalStore (phase 1). Phase 3 swaps in a Temporal-backed store."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, Literal

from hollow.core.types import Approval, ApprovalKind, ApprovalState, ApproverPolicy


class InMemoryApprovalStore:
    """Session-scoped approvals. `request` is idempotent while an approval for the same
    (session, skill, gate) is still REQUESTED. A decided approval is final until a new
    request is made after it (EXPIRED or re-ask after REJECTED is the caller's policy)."""

    def __init__(self) -> None:
        self._approvals: dict[str, Approval] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._reminders: dict[tuple[str, str], float] = {}
        self._lock = asyncio.Lock()

    async def request(
        self,
        *,
        session_id: str,
        skill: str | None,
        gate: str,
        reason: str,
        requested_by: str,
        approvers: ApproverPolicy | None = None,
        skill_digest: str | None = None,
        expires_at: float | None = None,
        decision_deadline: float | None = None,
        supersedes: str | None = None,
        justification: str | None = None,
        summary: str | None = None,
        summary_source: Literal["model", "requester", "template"] | None = None,
        shared: bool = True,
        kind: ApprovalKind = "gate",
        tool: str | None = None,
        args_digest: str | None = None,
        call_details: Mapping[str, Any] | None = None,
        args: Mapping[str, Any] | None = None,
    ) -> Approval:
        async with self._lock:
            existing = self._find(session_id, skill, gate, tool, args_digest)
            if existing is not None and existing.state is ApprovalState.REQUESTED:
                return existing
            approval = Approval(
                id=uuid.uuid4().hex,
                session_id=session_id,
                skill=skill,
                gate=gate,
                reason=reason,
                requested_by=requested_by,
                approvers=approvers or ApproverPolicy(),
                skill_digest=skill_digest,
                created_at=time.time(),
                expires_at=expires_at,
                decision_deadline=decision_deadline,
                supersedes=supersedes,
                justification=justification,
                summary=summary,
                summary_source=summary_source,
                shared=shared,
                kind=kind,
                tool=tool,
                args_digest=args_digest,
                call_details=dict(call_details) if call_details is not None else None,
                args=dict(args) if args is not None else None,
            )
            self._approvals[approval.id] = approval
            self._events[approval.id] = asyncio.Event()
            return approval

    async def find(
        self,
        *,
        session_id: str,
        skill: str | None,
        gate: str,
        tool: str | None = None,
        args_digest: str | None = None,
    ) -> Approval | None:
        async with self._lock:
            return self._find(session_id, skill, gate, tool, args_digest)

    def _find(
        self,
        session_id: str,
        skill: str | None,
        gate: str,
        tool: str | None = None,
        args_digest: str | None = None,
    ) -> Approval | None:
        """Most recent approval for the key (dicts keep insertion order)."""
        match = None
        for a in self._approvals.values():
            if (a.session_id, a.skill, a.gate, a.tool, a.args_digest) == (
                session_id, skill, gate, tool, args_digest,
            ):  # fmt: skip
                match = a
        return match

    async def consume(self, approval_id: str, *, at: float) -> Approval:
        async with self._lock:
            a = self._approvals.get(approval_id)
            if a is None:
                raise KeyError(f"unknown approval {approval_id!r}")
            if a.state is not ApprovalState.GRANTED or a.consumed_at is not None:
                raise ValueError(f"approval {approval_id} is not an unused grant")
            a = replace(a, consumed_at=at)
            self._approvals[approval_id] = a
            return a

    async def decide(
        self,
        approval_id: str,
        *,
        granted: bool,
        decided_by: str,
        note: str | None = None,
        effective_at: float | None = None,
        expires_at: float | None = None,
        via_standing: str | None = None,
    ) -> Approval:
        async with self._lock:
            current = self._approvals.get(approval_id)
            if current is None:
                raise KeyError(f"unknown approval {approval_id!r}")
            if current.state is not ApprovalState.REQUESTED:
                raise ValueError(f"approval {approval_id} already {current.state.value}")
            decided = replace(
                current,
                state=ApprovalState.GRANTED if granted else ApprovalState.REJECTED,
                decided_by=decided_by,
                note=note,
                effective_at=effective_at,
                expires_at=expires_at if expires_at is not None else current.expires_at,
                via_standing=via_standing,
            )
            self._approvals[approval_id] = decided
            self._events[approval_id].set()
            return decided

    async def expire_due(self, now: float) -> Sequence[Approval]:
        """Mark REQUESTED approvals past their decision_deadline (pre-v2 rows: expires_at) as
        EXPIRED; return them."""
        async with self._lock:
            out = []
            for aid, a in list(self._approvals.items()):
                due = a.decision_deadline if a.decision_deadline is not None else a.expires_at
                if a.state is ApprovalState.REQUESTED and due is not None and due <= now:
                    self._approvals[aid] = replace(a, state=ApprovalState.EXPIRED)
                    self._events[aid].set()
                    out.append(self._approvals[aid])
            return out

    async def update_summary(
        self,
        approval_id: str,
        *,
        summary: str,
        source: Literal["model", "requester", "template"],
        shared: bool,
    ) -> Approval:
        async with self._lock:
            current = self._approvals.get(approval_id)
            if current is None:
                raise KeyError(f"unknown approval {approval_id!r}")
            if current.state is not ApprovalState.REQUESTED:
                raise ValueError(f"approval {approval_id} already {current.state.value}")
            updated = replace(current, summary=summary, summary_source=source, shared=shared)
            self._approvals[approval_id] = updated
            return updated

    async def extend_deadline(self, approval_id: str, *, deadline: float, by: str) -> Approval:
        async with self._lock:
            current = self._approvals.get(approval_id)
            if current is None:
                raise KeyError(f"unknown approval {approval_id!r}")
            if current.state is not ApprovalState.REQUESTED:
                raise ValueError(f"approval {approval_id} already {current.state.value}")
            cur = (
                current.decision_deadline
                if current.decision_deadline is not None
                else current.expires_at
            )
            if cur is not None and deadline <= cur:
                raise ValueError("the new deadline must be later than the current one")
            updated = replace(current, decision_deadline=deadline)
            self._approvals[approval_id] = updated
            return updated

    async def set_reminder(self, approval_id: str, *, approver: str, remind_at: float) -> None:
        async with self._lock:
            if approval_id not in self._approvals:
                raise KeyError(f"unknown approval {approval_id!r}")
            self._reminders[(approval_id, approver)] = remind_at

    async def due_reminders(self, now: float) -> Sequence[tuple[str, str, float]]:
        async with self._lock:
            due = sorted(
                ((a, who, t) for (a, who), t in self._reminders.items() if t <= now),
                key=lambda r: r[2],
            )
            for a, who, _ in due:
                del self._reminders[(a, who)]
            return due

    async def list_reminders(self, approver: str) -> dict[str, float]:
        """approval id -> remind_at for this approver's pending (undelivered) reminders."""
        async with self._lock:
            return {a: t for (a, who), t in self._reminders.items() if who == approver}

    async def list_for_session(self, session_id: str) -> Sequence[Approval]:
        async with self._lock:
            return [a for a in self._approvals.values() if a.session_id == session_id]

    async def list_pending(self) -> Sequence[Approval]:
        async with self._lock:
            return [a for a in self._approvals.values() if a.state is ApprovalState.REQUESTED]

    async def get(self, approval_id: str) -> Approval | None:
        async with self._lock:
            return self._approvals.get(approval_id)

    async def wait(
        self,
        approval_id: str,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> Approval:
        """Block until the approval is decided or `timeout` seconds pass; returns its current
        state either way (check `.state`). Raises KeyError for an unknown id."""
        event = self._events.get(approval_id)
        if event is None:
            raise KeyError(f"unknown approval {approval_id!r}")
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except TimeoutError:
            pass
        return self._approvals[approval_id]


def rerequest_status(
    chain: Sequence[Approval], *, now: float, cooldown_s: float, max_rerequests: int
) -> tuple[bool, float | None, str]:
    """(can_rerequest, rerequest_after, reason) for one (session, skill, gate) history, oldest
    first. Pure. `rerequest_after` is the epoch time the cooldown ends (None when the cap is
    reached or the latest approval is not REJECTED/EXPIRED). The cooldown runs from when the
    latest request was made."""
    if not chain:
        return False, None, "there is no approval to request again"
    latest = chain[-1]
    if latest.state not in (ApprovalState.REJECTED, ApprovalState.EXPIRED):
        return False, None, f"the latest approval is {latest.state.value}"
    used = sum(1 for a in chain if a.supersedes is not None)
    if used >= max_rerequests:
        return False, None, f"the limit of {max_rerequests} re-requests has been reached"
    after = (latest.created_at or 0.0) + cooldown_s
    if now < after:
        return False, after, "please wait before requesting again"
    return True, after, "ok"
