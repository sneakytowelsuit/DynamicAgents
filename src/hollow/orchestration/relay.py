"""OutboxRelay: the bridge from the transactional outbox to Temporal.

Why a relay instead of the request handler calling Temporal? The decision and its outbox row are
committed in ONE database transaction. Calling Temporal from the handler would be a dual write
(DB succeeds, Temporal call fails or vice versa -> lost or phantom resumes). The relay is the
classic "transactional outbox" consumer: claim a row, start the workflow, mark the row done.

It is at-least-once (crash between start and complete -> the row reappears after its lease), and
that is fine because starting is idempotent: workflow id = the row's dedupe key.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Protocol

from hollow.host.stores import RESUME_TOPIC, Stores
from hollow.orchestration.models import ResumeInput

log = logging.getLogger(__name__)


class WorkflowStarter(Protocol):
    async def start_resume(self, inp: ResumeInput) -> bool:
        """Start the delivery workflow for this approval. Idempotent; True if newly started."""
        ...


class OutboxRelay:
    def __init__(
        self,
        stores: Stores,
        starter: WorkflowStarter,
        *,
        poll_s: float = 1.0,
        lease_s: float = 60.0,
        max_backoff_s: float = 300.0,
    ) -> None:
        self.stores, self.starter = stores, starter
        self.poll_s, self.lease_s, self.max_backoff_s = poll_s, lease_s, max_backoff_s
        self._stop = asyncio.Event()

    async def run_once(self) -> int:
        msgs = await self.stores.outbox.claim(RESUME_TOPIC, 10, self.lease_s)
        for m in msgs:
            try:
                aid = str(m.payload["approval_id"])
                a = await self.stores.approvals.get(aid)
                if a is not None and a.kind != "gate":  # skill_update reviews resume nothing
                    await self.stores.outbox.complete(m.id)
                    continue
                started = await self.starter.start_resume(
                    ResumeInput(
                        session_id=m.key,
                        approval_id=aid,
                        decided_by_name=m.payload.get("decided_by_name"),
                        # The outbox hides a `not_before` row until it is due, so normally we
                        # only see it then; passing effective_at lets Temporal own the wait too.
                        effective_at=a.effective_at if a is not None else None,
                    )
                )
                log.debug("relay: %s %s", "started" if started else "already running", aid)
                await self.stores.outbox.complete(m.id)
            except Exception as e:  # Temporal unreachable etc.: back off, row stays pending
                delay = min(2.0 ** max(m.attempts - 1, 0), self.max_backoff_s)
                log.warning("relay failed for outbox %s: %s", m.id, e)
                await self.stores.outbox.retry_later(m.id, f"{type(e).__name__}: {e}", delay)
        return len(msgs)

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                n = await self.run_once()
            except Exception:
                log.exception("outbox relay iteration failed")
                n = 0
            if n == 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), self.poll_s)

    def stop(self) -> None:
        self._stop.set()
