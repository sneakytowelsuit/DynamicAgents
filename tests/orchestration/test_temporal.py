"""End-to-end against a real Temporal dev server (see conftest). Durations are seconds because
the server's time-skipping test mode is not available here: each test waits in real time."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from temporalio.client import Client

from hollow.core.types import (
    ApprovalState,
    ApproverPolicy,
    InvokeRequest,
    Principal,
    SessionRecord,
)
from hollow.host.errors import Busy
from hollow.host.stores import RESUME_TOPIC
from hollow.orchestration.activities import HollowActivities
from hollow.orchestration.config import TemporalConfig
from hollow.orchestration.models import ResumeInput, delivery_id, lifecycle_id
from hollow.orchestration.relay import OutboxRelay
from hollow.orchestration.temporal import TemporalStarter, make_worker
from hollow.store import open_stores

OWNER = Principal(subject="owner-1", name="Owner")


@dataclass
class FakeRuntime:
    """RuntimeClient stand-in: records invocations; the first `busy` calls raise Busy."""

    busy: int = 0
    calls: list[tuple[float, InvokeRequest]] = field(default_factory=list)

    async def invoke(self, request: InvokeRequest) -> None:
        if self.busy > 0:
            self.busy -= 1
            raise Busy("session busy")
        self.calls.append((time.time(), request))


async def eventually(pred: Callable[[], Awaitable[bool] | bool], timeout: float = 15.0) -> None:  # noqa: ASYNC109
    end = time.time() + timeout
    while time.time() < end:
        r = pred()
        if (await r) if asyncio.iscoroutine(r) else r:
            return
        await asyncio.sleep(0.1)
    raise AssertionError("condition not met in time")


@dataclass
class Env:
    stores: Any
    runtime: FakeRuntime
    client: Client
    starter: TemporalStarter
    reminders: list[int]
    session_id: str

    async def new_approval(self, **kw: Any):
        return await self.stores.approvals.request(
            session_id=self.session_id, skill="deploy", gate="g", reason="r",
            requested_by="owner-1", approvers=ApproverPolicy(min_level="admin"), **kw,
        )  # fmt: skip

    async def grant(self, a, *, effective_at: float | None = None):
        """What ControlPlane.decide does: decision + outbox row in one transaction."""
        return await self.stores.decide_and_enqueue(
            a.id, granted=True, decided_by="boss", topic=RESUME_TOPIC, key=self.session_id,
            payload={"approval_id": a.id, "decided_by_name": "Boss"},
            dedupe_key=f"approval:{a.id}", effective_at=effective_at,
            not_before=None,  # relay delivers at once; Temporal owns the wait via effective_at
        )  # fmt: skip

    def relay(self, **kw: Any) -> OutboxRelay:
        return OutboxRelay(self.stores, self.starter, lease_s=kw.pop("lease_s", 0.05), **kw)


@pytest.fixture
async def env(temporal_address: str) -> AsyncIterator[Env]:
    client = await Client.connect(temporal_address)
    queue = f"test-{uuid.uuid4().hex[:8]}"  # isolate tests from each other
    cfg = TemporalConfig(address=temporal_address, task_queue=queue)
    async with open_stores(None) as stores:
        sid = f"s-{uuid.uuid4().hex[:6]}"
        await stores.sessions.create(SessionRecord(id=sid, owner=OWNER, title="t", created_at=0.0))
        runtime, reminders = FakeRuntime(), []

        async def notify() -> int:  # stands in for ControlPlane.deliver_reminders
            n = len(await stores.approvals.due_reminders(time.time()))
            reminders.append(n)
            return n

        acts = HollowActivities(stores, runtime, notify)  # type: ignore[arg-type]
        async with make_worker(client, cfg, acts):
            yield Env(stores, runtime, client, TemporalStarter(client, queue), reminders, sid)


async def test_granted_resume_delivered_exactly_once_despite_duplicate_relay(env: Env):
    a = await env.grant(await env.new_approval())
    # Two relays race for the same row (tiny lease: the second re-claims after the first).
    await asyncio.gather(env.relay().run_once(), env.relay().run_once())
    await env.starter.start_resume(ResumeInput(env.session_id, a.id))  # a third, explicit dup
    await eventually(lambda: len(env.runtime.calls) >= 1)
    await asyncio.sleep(1.0)  # give any (wrong) duplicate time to show up
    assert len(env.runtime.calls) == 1
    req = env.runtime.calls[0][1]
    assert req.request_id == f"approval:{a.id}" and req.user_token is None
    assert req.principal == OWNER and req.approval_id == a.id
    assert req.prompt and "Boss" in req.prompt


async def test_delivery_retries_while_runtime_is_busy(env: Env):
    env.runtime.busy = 2  # Temporal backs off 1s, 2s, then succeeds
    await env.grant(await env.new_approval())
    await env.relay().run_once()
    await eventually(lambda: len(env.runtime.calls) == 1, timeout=20)
    assert env.runtime.busy == 0


async def test_scheduled_grant_waits_for_effective_at(env: Env):
    eff = time.time() + 3.0
    a = await env.grant(await env.new_approval(), effective_at=eff)
    await env.relay().run_once()
    await asyncio.sleep(1.5)
    assert env.runtime.calls == []  # not before effective_at
    await eventually(lambda: len(env.runtime.calls) == 1)
    assert env.runtime.calls[0][0] >= eff - 0.05
    assert env.runtime.calls[0][1].approval_id == a.id


async def test_decision_deadline_expires_approval_and_emits_event(env: Env):
    a = await env.new_approval(decision_deadline=time.time() + 2.0)
    await env.starter.ensure_lifecycle(a.id)

    async def expired() -> bool:
        cur = await env.stores.approvals.get(a.id)
        return cur is not None and cur.state is ApprovalState.EXPIRED

    await eventually(expired)
    evs = await env.stores.events.since(env.session_id, 0)
    assert [e.event.data["state"] for e in evs if e.event.type == "approval_decided"] == ["expired"]


async def test_extending_the_deadline_signal_postpones_expiry(env: Env):
    a = await env.new_approval(decision_deadline=time.time() + 2.0)
    await env.starter.ensure_lifecycle(a.id)
    later = time.time() + 5.0
    await env.stores.approvals.extend_deadline(a.id, deadline=later, by="boss")
    await env.starter.ensure_lifecycle(a.id, extended=later)
    await asyncio.sleep(3.0)  # past the ORIGINAL deadline
    cur = await env.stores.approvals.get(a.id)
    assert cur is not None and cur.state is ApprovalState.REQUESTED
    await eventually(lambda: _state_is(env, a.id, ApprovalState.EXPIRED), timeout=10)


async def _state_is(env: Env, aid: str, st: ApprovalState) -> bool:
    cur = await env.stores.approvals.get(aid)
    return cur is not None and cur.state is st


async def test_snooze_reminder_fires_once(env: Env):
    a = await env.new_approval(decision_deadline=time.time() + 600)
    remind = time.time() + 1.0
    await env.stores.approvals.set_reminder(a.id, approver="boss", remind_at=remind)
    from hollow.orchestration.models import Snooze

    await env.starter.ensure_lifecycle(a.id, snoozed=Snooze("boss", remind))
    await eventually(lambda: sum(env.reminders) >= 1)
    await asyncio.sleep(1.5)
    assert sum(env.reminders) == 1  # raised once, row consumed
    # a decision stops the workflow
    handle = env.client.get_workflow_handle(lifecycle_id(a.id))
    await handle.signal("decided")
    await handle.result()


async def test_relay_crash_between_start_and_complete_does_not_duplicate(env: Env):
    a = await env.grant(await env.new_approval())

    class CrashOnce:
        """Outbox wrapper whose first complete() 'crashes' (the process died after start)."""

        def __init__(self, inner: Any) -> None:
            self.inner, self.crashed = inner, False

        def __getattr__(self, n: str) -> Any:
            return getattr(self.inner, n)

        async def complete(self, mid: str) -> None:
            if not self.crashed:
                self.crashed = True
                raise RuntimeError("simulated crash before complete")
            await self.inner.complete(mid)

    flaky = SimpleNamespace(outbox=CrashOnce(env.stores.outbox), approvals=env.stores.approvals)
    relay = OutboxRelay(flaky, env.starter, lease_s=0.05)  # type: ignore[arg-type]
    await relay.run_once()  # starts the workflow, then "crashes"; row goes to retry_later(1s)
    await asyncio.sleep(1.2)
    await relay.run_once()  # row is back: start again (no-op), complete
    await eventually(lambda: len(env.runtime.calls) == 1)
    await asyncio.sleep(0.5)
    assert len(env.runtime.calls) == 1
    assert env.stores.outbox._rows  # type: ignore[attr-defined]
    assert all(r["done"] for r in env.stores.outbox._rows.values())  # type: ignore[attr-defined]
    desc = await env.client.get_workflow_handle(delivery_id(a.id)).describe()
    assert desc.id == delivery_id(a.id)


async def test_app_lifespan_selects_temporal_and_hooks_start_workflows(
    env: Env, temporal_address: str, monkeypatch: pytest.MonkeyPatch
):
    """orchestrator.kind=temporal (via env until HollowConfig has the field): the lifespan builds
    a TemporalOrchestrator, and ControlPlane.on_approval_created starts the lifecycle workflow."""
    from hollow.core.config import HollowConfig
    from hollow.orchestration.temporal import TemporalOrchestrator
    from hollow.server.app import create_app

    monkeypatch.setenv("HOLLOW_ORCHESTRATOR", "temporal")
    monkeypatch.setenv("HOLLOW_TEMPORAL_ADDRESS", temporal_address)
    monkeypatch.setenv("HOLLOW_TEMPORAL_TASK_QUEUE", "app-embedded")
    app = create_app(stores=env.stores, client=env.runtime, config=HollowConfig())  # type: ignore[arg-type]
    async with app.router.lifespan_context(app):
        cp = app.state.holder["cp"]
        assert isinstance(cp.orchestrator, TemporalOrchestrator)
        a = await env.new_approval(decision_deadline=time.time() + 600)
        await cp.on_approval_created(a.id)
        desc = await env.client.get_workflow_handle(lifecycle_id(a.id)).describe()
        assert desc.status is not None and desc.status.name == "RUNNING"
        await env.client.get_workflow_handle(lifecycle_id(a.id)).terminate()
