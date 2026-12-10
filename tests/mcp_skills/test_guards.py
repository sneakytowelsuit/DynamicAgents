"""Every session-resume path refuses `kind="skill_update"` approvals, even if a resume message
for one ever reached the outbox (defence in depth: the decide path enqueues none)."""

from __future__ import annotations

from typing import Any

import pytest

from hollow.core.types import ApproverPolicy
from hollow.orchestration.activities import HollowActivities
from hollow.orchestration.models import ResumeInput
from hollow.orchestration.relay import OutboxRelay
from hollow.server.sessions import OutboxWorker
from hollow.store import Stores

SID = "skill-source:mcp:skills"


async def review(stores: Stores, kind: Any = "skill_update"):
    return await stores.approvals.request(
        session_id=SID if kind == "skill_update" else "s1", skill="text-stats", gate="skill-update",
        reason="r", requested_by=SID, approvers=ApproverPolicy(min_level="admin"),
        kind=kind, args_digest="d",
    )  # fmt: skip


class Boom:
    async def invoke(self, req: Any) -> None:
        raise AssertionError(f"a session was resumed: {req}")


async def test_outbox_worker_drops_a_resume_for_a_review(stores: Stores) -> None:
    a = await review(stores)
    await stores.outbox.enqueue("resume", SID, {"approval_id": a.id}, dedupe_key="x")
    assert await OutboxWorker(stores, Boom()).run_once() == 1  # type: ignore[arg-type]
    assert await stores.outbox.claim("resume", 10, 60.0) == []  # completed, not retried


async def test_temporal_relay_drops_a_resume_for_a_review(stores: Stores) -> None:
    started: list[ResumeInput] = []

    class Starter:
        async def start_resume(self, inp: ResumeInput) -> bool:
            started.append(inp)
            return True

    a = await review(stores)
    await stores.outbox.enqueue("resume", SID, {"approval_id": a.id}, dedupe_key="x")
    assert await OutboxRelay(stores, Starter()).run_once() == 1
    assert started == []
    assert await stores.outbox.claim("resume", 10, 60.0) == []


async def test_temporal_activity_does_not_deliver_a_resume_for_a_review(stores: Stores) -> None:
    a = await review(stores)
    acts = HollowActivities(stores, Boom())  # type: ignore[arg-type]
    inp = ResumeInput(session_id=SID, approval_id=a.id, decided_by_name=None, effective_at=None)
    assert await acts.deliver_resume(inp) == "dropped:not-a-session-approval"


@pytest.fixture
async def stores():  # in-memory is enough: these paths read kind only
    from hollow.store import open_stores

    async with open_stores(None) as s:
        yield s
