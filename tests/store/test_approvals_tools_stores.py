"""Wave 4 conformance (docs/wave4.md): tool-stage approval keys, single-use consumption and the
skill_update kind, over both backends."""

from __future__ import annotations

import asyncio
import time

import pytest

from hollow.core.types import ApprovalState, ApproverPolicy
from hollow.store import Stores

pytestmark = pytest.mark.asyncio

POL = ApproverPolicy(min_level="manager")


async def req(stores: Stores, **kw):
    args = dict(
        session_id="s", skill="ticket-admin", gate="bulk_close_approved", reason="r",
        requested_by="alice", approvers=POL,
    )  # fmt: skip
    args.update(kw)
    return await stores.approvals.request(**args)


async def test_defaults_are_gate_kind_without_tool(stores: Stores) -> None:
    a = await req(stores)
    assert (a.kind, a.tool, a.args_digest, a.consumed_at) == ("gate", None, None, None)


async def test_tool_and_args_are_part_of_the_key(stores: Stores) -> None:
    skill_level = await req(stores)
    t1 = await req(stores, tool="mcp__tickets__close", args_digest="d1")
    t1_again = await req(stores, tool="mcp__tickets__close", args_digest="d1")
    t2 = await req(stores, tool="mcp__tickets__close", args_digest="d2")
    whole_tool = await req(stores, tool="mcp__tickets__close")
    assert t1.id == t1_again.id
    assert len({skill_level.id, t1.id, t2.id, whole_tool.id}) == 4
    ap = stores.approvals
    assert (
        await ap.find(session_id="s", skill="ticket-admin", gate="bulk_close_approved")
    ).id == skill_level.id
    found = await ap.find(session_id="s", skill="ticket-admin", gate="bulk_close_approved",
                          tool="mcp__tickets__close", args_digest="d2")  # fmt: skip
    assert found.id == t2.id
    found = await ap.find(session_id="s", skill="ticket-admin", gate="bulk_close_approved",
                          tool="mcp__tickets__close")  # fmt: skip
    assert found.id == whole_tool.id


async def test_consume_is_single_use_and_atomic(stores: Stores) -> None:
    a = await req(stores, tool="mcp__tickets__close", args_digest="d1")
    with pytest.raises(ValueError):
        await stores.approvals.consume(a.id, at=time.time())  # not granted yet
    await stores.approvals.decide(a.id, granted=True, decided_by="frank")
    results = await asyncio.gather(
        *(stores.approvals.consume(a.id, at=time.time()) for _ in range(5)),
        return_exceptions=True,
    )
    ok = [r for r in results if not isinstance(r, BaseException)]
    assert len(ok) == 1 and ok[0].consumed_at is not None
    assert all(isinstance(r, ValueError) for r in results if isinstance(r, BaseException))
    got = await stores.approvals.get(a.id)
    assert got.state is ApprovalState.GRANTED and got.consumed_at is not None
    with pytest.raises(KeyError):
        await stores.approvals.consume("nope", at=time.time())


async def test_skill_update_kind_roundtrips(stores: Stores) -> None:
    a = await req(stores, session_id="skill-source:mcp:skills", skill="pdf", gate="skill-update",
                  kind="skill_update", skill_digest="abc")  # fmt: skip
    got = await stores.approvals.get(a.id)
    assert got.kind == "skill_update" and got.skill_digest == "abc"


async def test_call_details_roundtrip(stores: Stores) -> None:
    details = {"older_than_days": 90, "projects": ["A", "B"], "dry_run": False}
    a = await req(stores, tool="mcp__tickets__close", args_digest="d9", call_details=details)
    assert a.call_details == details
    got = await stores.approvals.get(a.id)
    assert got is not None and got.call_details == details
    plain = await req(stores, gate="other")
    assert plain.call_details is None


async def test_full_args_roundtrip(stores: Stores) -> None:
    args = {"days": 30, "nested": {"b": [1, 2.5], "a": None}}
    a = await req(stores, tool="mcp__tickets__close", args_digest="d10", args=args)
    got = await stores.approvals.get(a.id)
    assert got is not None and got.args == args
    plain = await req(stores, tool="mcp__tickets__close", args_digest="d11")
    assert plain.args is None
