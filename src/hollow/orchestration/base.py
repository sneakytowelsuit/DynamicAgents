"""The Orchestrator protocol: who drives the *time-based* parts of approvals.

Time-based duties: deliver the resume turn (with retries and `not_before`), expire a REQUESTED
approval at its decision deadline, and raise an approver's snooze reminder. Two
implementations satisfy it; hollow.yaml's `orchestrator.kind` picks one.

The hooks are *notifications*, never the source of truth: the database (decision + outbox row in
one transaction) is. A hook that fails or is skipped must only delay things, never lose them.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from hollow.core.types import Approval


@runtime_checkable
class Orchestrator(Protocol):
    async def start(self) -> None:
        """Begin background work (loops / worker). Called from the app lifespan."""
        ...

    async def stop(self) -> None: ...

    async def on_approval_created(self, approval: Approval) -> None: ...

    async def on_approval_decided(self, approval: Approval) -> None: ...

    async def on_approval_snoozed(
        self, approval_id: str, approver: str, remind_at: float
    ) -> None: ...

    async def on_deadline_extended(self, approval_id: str, deadline: float) -> None: ...
