"""TemporalOrchestrator: relay + lifecycle workflows + (optionally) an embedded worker."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.worker import Worker

from hollow.core.types import Approval, ApprovalState, RuntimeClient
from hollow.host.stores import Stores
from hollow.orchestration.activities import HollowActivities
from hollow.orchestration.config import TemporalConfig
from hollow.orchestration.models import (
    LifecycleInput,
    ResumeInput,
    Snooze,
    delivery_id,
    lifecycle_id,
)
from hollow.orchestration.relay import OutboxRelay
from hollow.orchestration.workflows import ApprovalLifecycleWorkflow, ResumeDeliveryWorkflow

log = logging.getLogger(__name__)
WORKFLOWS = [ResumeDeliveryWorkflow, ApprovalLifecycleWorkflow]


async def connect(cfg: TemporalConfig) -> Client:
    return await Client.connect(cfg.address, namespace=cfg.namespace)


def make_worker(client: Client, cfg: TemporalConfig, activities: HollowActivities) -> Worker:
    """Used by both the embedded worker and `hollow-temporal-worker`."""
    return Worker(
        client, task_queue=cfg.task_queue, workflows=WORKFLOWS, activities=activities.all()
    )


class TemporalStarter:
    """Starts workflows idempotently. This is the whole "no duplicate" story:
    * id_conflict_policy=USE_EXISTING: a second start while one is running returns it;
    * id_reuse_policy=REJECT_DUPLICATE: a second start after it finished raises
      WorkflowAlreadyStartedError, which we treat as "already done"."""

    def __init__(self, client: Client, task_queue: str) -> None:
        self.client, self.task_queue = client, task_queue

    async def start_resume(self, inp: ResumeInput) -> bool:
        try:
            handle = await self.client.start_workflow(
                ResumeDeliveryWorkflow.run,
                inp,
                id=delivery_id(inp.approval_id),
                task_queue=self.task_queue,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            )
        except WorkflowAlreadyStartedError:
            return False
        # With USE_EXISTING the handle for an already-running workflow comes back normally;
        # `first_execution_run_id` is not enough to tell, so we simply report "ensured".
        return handle is not None

    async def ensure_lifecycle(self, approval_id: str, **signal: Any) -> None:
        """Start the lifecycle workflow if absent. If `signal` = {name: arg}, deliver it in the
        same call (signal-with-start): the signal is never lost to a start/signal race."""
        kwargs: dict[str, Any] = {}
        if signal:
            ((name, arg),) = signal.items()
            kwargs["start_signal"] = name
            if arg is not None:
                kwargs["start_signal_args"] = [arg]
        try:
            await self.client.start_workflow(
                ApprovalLifecycleWorkflow.run,
                LifecycleInput(approval_id),
                id=lifecycle_id(approval_id),
                task_queue=self.task_queue,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                **kwargs,
            )
        except WorkflowAlreadyStartedError:
            pass  # it already finished (approval no longer REQUESTED): nothing to do


class TemporalOrchestrator:
    def __init__(
        self,
        stores: Stores,
        client: RuntimeClient,
        cfg: TemporalConfig,
        *,
        deliver_reminders: Callable[[], Awaitable[Any]] | None = None,
        temporal_client: Client | None = None,  # tests inject their own
    ) -> None:
        self.stores, self.runtime_client, self.cfg = stores, client, cfg
        self._deliver_reminders = deliver_reminders
        self._tclient = temporal_client
        self.starter: TemporalStarter | None = None
        self.relay: OutboxRelay | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._worker: Worker | None = None

    async def start(self) -> None:
        tc = self._tclient or await connect(self.cfg)  # fail fast if the server is unreachable
        self.starter = TemporalStarter(tc, self.cfg.task_queue)
        self.relay = OutboxRelay(self.stores, self.starter, poll_s=self.cfg.relay_poll_s)
        if self.cfg.embed_worker:
            acts = HollowActivities(self.stores, self.runtime_client, self._deliver_reminders)
            worker = make_worker(tc, self.cfg, acts)
            self._tasks.append(asyncio.create_task(worker.run()))
            self._worker = worker
        self._tasks.append(asyncio.create_task(self.relay.run()))
        self._tasks.append(asyncio.create_task(self._reconcile_loop()))

    async def stop(self) -> None:
        if self.relay:
            self.relay.stop()
        if self._worker is not None:
            with contextlib.suppress(Exception):
                await self._worker.shutdown()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    async def reconcile(self) -> int:
        """Level-triggered safety net: every REQUESTED approval must have a lifecycle workflow.
        Approvals are created by the runtime process (which knows nothing about Temporal), so
        this is how they get one. Starting is idempotent, so running it often is harmless."""
        assert self.starter is not None
        pending = [a for a in await self.stores.approvals.list_pending() if a.kind == "gate"]
        for a in pending:
            await self.starter.ensure_lifecycle(a.id)
        return len(pending)

    async def _reconcile_loop(self) -> None:
        while True:
            try:
                await self.reconcile()
            except Exception:
                log.exception("approval reconcile failed")
            await asyncio.sleep(self.cfg.reconcile_s)

    # -- hooks (best effort, never raise into the request path) --------------------------

    async def _safe(self, what: str, coro: Awaitable[Any]) -> None:
        try:
            await coro
        except Exception:
            log.warning("temporal hook %s failed (reconcile/DB will catch up)", what, exc_info=True)

    async def on_approval_created(self, approval: Approval) -> None:
        if self.starter and approval.state is ApprovalState.REQUESTED and approval.kind == "gate":
            await self._safe("created", self.starter.ensure_lifecycle(approval.id))

    async def on_approval_decided(self, approval: Approval) -> None:
        """Tell the lifecycle workflow to stop timing. (The resume itself goes through the
        outbox relay, not through here.) Signalling a finished/absent workflow is harmless."""
        if self.starter:
            handle = self.starter.client.get_workflow_handle(lifecycle_id(approval.id))
            await self._safe("decided", handle.signal(ApprovalLifecycleWorkflow.decided))

    async def on_approval_snoozed(self, approval_id: str, approver: str, remind_at: float) -> None:
        if self.starter:
            await self._safe(
                "snoozed",
                self.starter.ensure_lifecycle(approval_id, snoozed=Snooze(approver, remind_at)),
            )

    async def on_deadline_extended(self, approval_id: str, deadline: float) -> None:
        if self.starter:
            await self._safe(
                "extended", self.starter.ensure_lifecycle(approval_id, extended=deadline)
            )
