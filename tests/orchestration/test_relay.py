"""Unit tests of the outbox relay with a fake workflow starter (no Temporal server)."""

from __future__ import annotations

from hollow.core.types import ApproverPolicy
from hollow.host.stores import RESUME_TOPIC
from hollow.orchestration.models import ResumeInput
from hollow.orchestration.relay import OutboxRelay
from hollow.store import open_stores


class FakeStarter:
    def __init__(self, fail: int = 0) -> None:
        self.calls: list[ResumeInput] = []
        self.fail = fail

    async def start_resume(self, inp: ResumeInput) -> bool:
        if self.fail:
            self.fail -= 1
            raise ConnectionError("temporal down")
        self.calls.append(inp)
        return True


async def _decided(stores, *, effective_at: float | None = None):
    a = await stores.approvals.request(
        session_id="s1", skill="k", gate="g", reason="r", requested_by="u",
        approvers=ApproverPolicy(min_level="admin"),
    )  # fmt: skip
    await stores.decide_and_enqueue(
        a.id, granted=True, decided_by="boss", topic=RESUME_TOPIC, key="s1",
        payload={"approval_id": a.id, "decided_by_name": "Boss"},
        dedupe_key=f"approval:{a.id}", effective_at=effective_at,
    )  # fmt: skip
    return a


async def test_relay_starts_and_completes_row():
    async with open_stores(None) as stores:
        a = await _decided(stores, effective_at=None)
        starter = FakeStarter()
        relay = OutboxRelay(stores, starter, lease_s=0.01)  # type: ignore[arg-type]
        assert await relay.run_once() == 1
        assert [(c.session_id, c.approval_id, c.decided_by_name) for c in starter.calls] == [
            ("s1", a.id, "Boss")
        ]
        assert await relay.run_once() == 0  # row is done: nothing left to claim


async def test_relay_backs_off_when_temporal_is_down_then_recovers():
    async with open_stores(None) as stores:
        await _decided(stores)
        starter = FakeStarter(fail=1)
        relay = OutboxRelay(stores, starter, lease_s=0.01)  # type: ignore[arg-type]
        assert await relay.run_once() == 1 and not starter.calls  # failed -> retry_later(1s)
        assert await relay.run_once() == 0  # still backing off
        stores.outbox._rows[next(iter(stores.outbox._rows))]["visible_at"] = 0  # type: ignore[attr-defined]
        assert await relay.run_once() == 1 and len(starter.calls) == 1


async def test_relay_passes_scheduled_effective_at_to_the_workflow():
    async with open_stores(None) as stores:
        await _decided(stores, effective_at=4102444800.0)
        starter = FakeStarter()
        await OutboxRelay(stores, starter, lease_s=0.01).run_once()  # type: ignore[arg-type]
        assert starter.calls[0].effective_at == 4102444800.0
