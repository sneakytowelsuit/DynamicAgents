import asyncio

import pytest

from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.types import ApprovalState

K = {"session_id": "s1", "skill": "sk", "gate": "g"}


async def test_lifecycle_and_scoping():
    st = InMemoryApprovalStore()
    a = await st.request(**K, reason="r", requested_by="u")
    assert (await st.request(**K, reason="r", requested_by="u")).id == a.id  # idempotent
    assert await st.find(session_id="s2", skill="sk", gate="g") is None
    d = await st.decide(a.id, granted=True, decided_by="boss", note="ok")
    assert d.state is ApprovalState.GRANTED
    assert (await st.find(**K)).state is ApprovalState.GRANTED
    assert len(await st.list_for_session("s1")) == 1
    with pytest.raises(ValueError):
        await st.decide(a.id, granted=False, decided_by="x")
    with pytest.raises(KeyError):
        await st.decide("nope", granted=True, decided_by="x")


async def test_wait():
    st = InMemoryApprovalStore()
    a = await st.request(**K, reason="r", requested_by="u")
    assert (await st.wait(a.id, 0.01)).state is ApprovalState.REQUESTED
    asyncio.get_running_loop().call_later(
        0.01, lambda: asyncio.ensure_future(st.decide(a.id, granted=False, decided_by="b"))
    )
    assert (await st.wait(a.id, 2)).state is ApprovalState.REJECTED
