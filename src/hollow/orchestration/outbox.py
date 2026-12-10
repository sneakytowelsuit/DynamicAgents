"""OutboxOrchestrator: today's behaviour, behind the Orchestrator protocol.

Two polling loops, no extra infrastructure:
* `OutboxWorker.run` claims `resume` rows and delivers them (retry with backoff via the outbox);
* a sweeper calls `ControlPlane.sweep_expired` (expire lapsed approvals + due reminders).
The hooks are no-ops: polling finds everything by itself.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from hollow.core.types import Approval

log = logging.getLogger(__name__)


class OutboxOrchestrator:
    def __init__(self, worker: Any, cp: Any, *, sweep_interval_s: float = 60.0) -> None:
        self.worker = worker  # hollow.server.sessions.OutboxWorker
        self.cp = cp  # hollow.server.sessions.ControlPlane
        self.sweep_interval_s = sweep_interval_s
        self._tasks: list[asyncio.Task[None]] = []

    async def start(self) -> None:
        self._tasks = [asyncio.create_task(self.worker.run())]
        if self.sweep_interval_s > 0:
            self._tasks.append(asyncio.create_task(self._sweeper()))

    async def _sweeper(self) -> None:
        while True:
            await asyncio.sleep(self.sweep_interval_s)
            try:
                await self.cp.sweep_expired()
            except Exception:
                log.exception("approval sweep failed")

    async def stop(self) -> None:
        self.worker.stop()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    async def on_approval_created(self, approval: Approval) -> None: ...

    async def on_approval_decided(self, approval: Approval) -> None: ...

    async def on_approval_snoozed(
        self, approval_id: str, approver: str, remind_at: float
    ) -> None: ...

    async def on_deadline_extended(self, approval_id: str, deadline: float) -> None: ...
