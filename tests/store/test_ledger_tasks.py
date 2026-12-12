"""LedgerStore and TaskStore: one suite over the memory and Postgres backends."""

from __future__ import annotations

import asyncio

import pytest

from hollow.core.types import LedgerEntry, McpTask
from hollow.store import Stores


async def test_ledger_roundtrip_upsert_and_revoke(stores: Stores) -> None:
    led = stores.ledgers
    assert await led.load("s1") == []
    await led.record("s1", "alice", LedgerEntry("git", ("Bash(git:*)", "mcp__t__*"), "d1", 10.0))
    await led.record("s1", "alice", LedgerEntry("pdf", ("Read",), None, 11.0))
    await led.record("s2", "bob", LedgerEntry("other", ("Read",), None, 1.0))
    got = await led.load("s1")
    assert [e.skill for e in got] == ["git", "pdf"]
    assert got[0].patterns == ("Bash(git:*)", "mcp__t__*") and got[0].digest == "d1"
    await led.record("s1", "alice", LedgerEntry("git", ("Read",), "d2", 12.0))  # idempotent upsert
    got = await led.load("s1")
    assert {e.skill: e.patterns for e in got}["git"] == ("Read",)
    await led.revoke("s1", "git")
    await led.revoke("s1", "nope")
    assert [e.skill for e in await led.load("s1")] == ["pdf"]
    assert [e.skill for e in await led.load("s2")] == ["other"]  # per session


def mk(tid: str = "t1", **kw) -> McpTask:
    base = dict(
        task_id=tid, session_id="s1", owner="alice", kind="tool", name="mcp__t__x",
        server="t", tool="x", args={"a": 1, "n": {"b": [1, 2]}}, approval_ids=("ap1",),
        request_id="r1", created_at=1.0, updated_at=1.0, ttl_ms=1000, poll_interval_ms=50,
    )  # fmt: skip
    return McpTask(**{**base, **kw})  # type: ignore[arg-type]


async def test_task_roundtrip_and_lookup(stores: Stores) -> None:
    t = await stores.tasks.create(mk(status_message="waiting"))
    got = await stores.tasks.get("t1")
    assert got is not None and got.args == t.args == {"a": 1, "n": {"b": [1, 2]}}
    assert got.approval_ids == ("ap1",) and got.status == "working" and got.pending
    assert [x.task_id for x in await stores.tasks.for_approval("ap1")] == ["t1"]
    assert await stores.tasks.for_approval("other") == []
    assert await stores.tasks.get("missing") is None
    with pytest.raises(Exception):  # noqa: B017  (duplicate id: backend-specific error type)
        await stores.tasks.create(mk())


async def test_claim_is_single_use_and_fences_denial(stores: Stores) -> None:
    await stores.tasks.create(mk())
    wins = await asyncio.gather(*(stores.tasks.claim("t1", f"c{i}", at=2.0) for i in range(5)))
    won = [w for w in wins if w is not None]
    assert len(won) == 1 and won[0].claim_token is not None
    # a pending-phase finish (denial/cancel/expiry) can no longer win once claimed
    assert await stores.tasks.finish("t1", status="cancelled", at=3.0) is None
    # only the claim holder finishes it
    assert await stores.tasks.finish("t1", status="completed", at=3.0, claim_token="x") is None
    done = await stores.tasks.finish(
        "t1", status="completed", at=3.0, claim_token=won[0].claim_token,
        result={"content": []}, disposition="approved-executed",
    )  # fmt: skip
    assert done is not None and done.status == "completed" and done.terminal
    assert done.disposition == "approved-executed" and done.result == {"content": []}
    # terminal is final
    assert await stores.tasks.claim("t1", "late", at=4.0) is None
    assert (
        await stores.tasks.finish("t1", status="failed", at=4.0, claim_token=won[0].claim_token)
        is None
    )
    assert await stores.tasks.for_approval("ap1") == []


async def test_pending_finish_competes_with_claim(stores: Stores) -> None:
    await stores.tasks.create(mk("a"))
    await stores.tasks.create(mk("b", approval_ids=("ap2",)))
    d = await stores.tasks.finish(
        "a", status="completed", at=2.0, disposition="denied-not-executed"
    )
    assert d is not None and d.status == "completed"
    assert await stores.tasks.claim("a", "c", at=3.0) is None  # fenced against execution
    assert [t.task_id for t in await stores.tasks.list_open()] == ["b"]
    await stores.tasks.set_message("b", "still waiting", at=5.0)
    b = await stores.tasks.get("b")
    assert b is not None and b.status_message == "still waiting" and b.updated_at == 5.0
