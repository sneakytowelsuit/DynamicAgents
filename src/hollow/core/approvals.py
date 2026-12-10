"""In-memory ApprovalStore (phase 1). Phase 3 swaps in a Temporal-backed store."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Sequence
from dataclasses import replace

from hollow.core.types import Approval, ApprovalState, ApproverPolicy


class InMemoryApprovalStore:
    """Session-scoped approvals. `request` is idempotent while an approval for the same
    (session, skill, gate) is still REQUESTED. A decided approval is final until a new
    request is made after it (EXPIRED or re-ask after REJECTED is the caller's policy)."""

    def __init__(self) -> None:
        self._approvals: dict[str, Approval] = {}
        self._events: dict[str, asyncio.Event] = {}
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
    ) -> Approval:
        async with self._lock:
            existing = self._find(session_id, skill, gate)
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
            )
            self._approvals[approval.id] = approval
            self._events[approval.id] = asyncio.Event()
            return approval

    async def find(self, *, session_id: str, skill: str | None, gate: str) -> Approval | None:
        async with self._lock:
            return self._find(session_id, skill, gate)

    def _find(self, session_id: str, skill: str | None, gate: str) -> Approval | None:
        """Most recent approval for the key (dicts keep insertion order)."""
        match = None
        for a in self._approvals.values():
            if a.session_id == session_id and a.skill == skill and a.gate == gate:
                match = a
        return match

    async def decide(
        self, approval_id: str, *, granted: bool, decided_by: str, note: str | None = None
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
            )
            self._approvals[approval_id] = decided
            self._events[approval_id].set()
            return decided

    async def expire_due(self, now: float) -> Sequence[Approval]:
        """Mark REQUESTED approvals whose expires_at <= now as EXPIRED; return them."""
        async with self._lock:
            out = []
            for aid, a in list(self._approvals.items()):
                if (
                    a.state is ApprovalState.REQUESTED
                    and a.expires_at is not None
                    and a.expires_at <= now
                ):
                    self._approvals[aid] = replace(a, state=ApprovalState.EXPIRED)
                    self._events[aid].set()
                    out.append(self._approvals[aid])
            return out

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
