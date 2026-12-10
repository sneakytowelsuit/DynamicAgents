"""Temporal activities: ALL the I/O. They run in the worker process and may be retried, so each
is idempotent. Dependencies (stores, RuntimeClient, ...) arrive through a class instance, which is
how you give activities state in Temporal (there is no global DI)."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from hollow.core.types import ApprovalState, HollowEvent, InvokeKind, InvokeRequest, RuntimeClient
from hollow.host.stores import Stores
from hollow.orchestration.models import (
    DELIVER_REMINDERS,
    DELIVER_RESUME,
    EXPIRE_DUE,
    LOAD_TIMING,
    ApprovalTiming,
    ResumeInput,
)

log = logging.getLogger(__name__)


class HollowActivities:
    def __init__(
        self,
        stores: Stores,
        client: RuntimeClient,
        deliver_reminders: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self.stores = stores
        self.client = client
        # Turning a due snooze into an approver notification. Notifications live in the API
        # process's memory (ControlPlane.deliver_reminders), so this callback is only meaningful
        # when the worker is embedded in the API. Standalone workers just log.
        self._deliver_reminders = deliver_reminders

    @activity.defn(name=DELIVER_RESUME)
    async def deliver_resume(self, inp: ResumeInput) -> str:
        """Same turn OutboxWorker delivers: APPROVAL_DECIDED as the session owner, no user token.
        Raising (e.g. Busy) makes Temporal retry per the workflow's RetryPolicy."""
        from hollow.server.sessions import OutboxWorker  # for its continuation-prompt wording

        review = await self.stores.approvals.get(inp.approval_id)
        if review is not None and review.kind != "gate":
            return "dropped:not-a-session-approval"  # skill_update reviews resume nothing
        rec = await self.stores.sessions.get(inp.session_id)
        if rec is None:
            # Retrying cannot fix an unknown session: end the workflow instead of looping.
            log.warning("dropping resume for unknown session %s", inp.session_id)
            return "dropped:unknown-session"
        prompt = await OutboxWorker(self.stores, self.client).continuation_prompt(
            inp.approval_id, {"decided_by_name": inp.decided_by_name}
        )
        await self.client.invoke(
            InvokeRequest(
                InvokeKind.APPROVAL_DECIDED,
                inp.session_id,
                f"approval:{inp.approval_id}",  # idempotency key the runtime de-duplicates on
                rec.owner,
                prompt=prompt,
                approval_id=inp.approval_id,
                user_token=None,
            )
        )
        return "delivered"

    @activity.defn(name=LOAD_TIMING)
    async def load_approval_timing(self, approval_id: str) -> ApprovalTiming:
        a = await self.stores.approvals.get(approval_id)
        if a is None:
            raise ApplicationError(f"unknown approval {approval_id}", non_retryable=True)
        deadline = a.decision_deadline if a.decision_deadline is not None else a.expires_at
        return ApprovalTiming(a.state.value, deadline)

    @activity.defn(name=EXPIRE_DUE)
    async def expire_due_approvals(self, approval_id: str) -> bool:
        """ApprovalStore only offers a bulk `expire_due(now)`. We call it and announce every
        approval it expired (same event the sweeper emits), then report whether OURS was one."""
        expired = await self.stores.approvals.expire_due(time.time())
        for a in expired:
            evs = await self.stores.events.since(a.session_id, 0)
            rid = next((s.event.request_id for s in reversed(evs) if s.event.request_id), "")
            await self.stores.events.append(
                HollowEvent(
                    "approval_decided",
                    a.session_id,
                    rid,
                    {
                        "approval_id": a.id,
                        "skill": a.skill,
                        "gate": a.gate,
                        "granted": False,
                        "state": ApprovalState.EXPIRED.value,
                    },
                )
            )
        return any(a.id == approval_id for a in expired)

    @activity.defn(name=DELIVER_REMINDERS)
    async def deliver_reminders(self) -> int:
        if self._deliver_reminders is None:
            log.warning("reminder due but this worker cannot notify approvers (not embedded)")
            return 0
        return int(await self._deliver_reminders() or 0)

    def all(self) -> list[Callable[..., Any]]:
        return [
            self.deliver_resume,
            self.load_approval_timing,
            self.expire_due_approvals,
            self.deliver_reminders,
        ]
