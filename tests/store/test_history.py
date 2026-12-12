"""HistoryStore (hollow.store.history): memory and Postgres behave identically."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from hollow.store.history import HistoryEvent

BASE = HistoryEvent(
    ts=100.0, session_id="s1", principal="bob", harness="h", action="Read", kind="request",
    status="allowed",
)  # fmt: skip


async def test_append_orders_and_never_trusts_the_ordinal(stores):
    h = stores.history
    a = await h.append(replace(BASE, ordinal=999, ts=1.0, fields={"k": "v"}, tags=("secret",)))
    b = await h.append(replace(BASE, ts=2.0, kind="response", status="ok"))
    assert 0 < a.ordinal < b.ordinal
    got = await h.query()
    assert [e.ordinal for e in got] == [a.ordinal, b.ordinal]
    assert got[0].fields == {"k": "v"} and got[0].tags == ("secret",) and got[1].kind == "response"


async def test_query_scopes(stores):
    h = stores.history
    await h.append(replace(BASE, ts=1.0))
    await h.append(replace(BASE, ts=2.0, session_id="s2"))
    await h.append(replace(BASE, ts=3.0, principal="eve"))
    assert len(await h.query(principal="bob")) == 2
    assert len(await h.query(principal="bob", session_id="s2")) == 1
    assert [e.ts for e in await h.query(since_ts=2.0)] == [2.0, 3.0]
    assert [e.ts for e in await h.query(limit=2)] == [2.0, 3.0]  # the LAST two, in order


async def test_request_rows_are_private_to_their_gate(stores):
    h = stores.history
    await h.append(replace(BASE, gate="a"))
    await h.append(replace(BASE, gate="b"))
    await h.append(replace(BASE, gate=None))  # written by an enforcement point: everyone sees it
    await h.append(replace(BASE, kind="response", status="ok", gate=None))
    assert len(await h.query(gate="a")) == 3
    assert len(await h.query(gate="b")) == 3
    assert len(await h.query()) == 4


async def test_dedupe_key_makes_a_write_idempotent(stores):
    h = stores.history
    a = await h.append(replace(BASE, action="approval"), dedupe_key="approval:1")
    b = await h.append(replace(BASE, action="approval", ts=999.0), dedupe_key="approval:1")
    assert a.ordinal == b.ordinal and b.ts == 100.0
    assert len(await h.query()) == 1


async def test_prune_deletes_old_rows_only(stores):
    h = stores.history
    for ts in (10.0, 20.0, 30.0):
        await h.append(replace(BASE, ts=ts))
    assert await h.prune(25.0) == 2
    assert [e.ts for e in await h.query()] == [30.0]


async def test_section_serialises_and_sees_its_own_writes(stores):
    h = stores.history
    inside = 0
    worst = 0

    async def worker(i: int) -> None:
        nonlocal inside, worst
        async with h.section("gate", "bob") as tx:
            inside += 1
            worst = max(worst, inside)
            seen = len(await tx.query(principal="bob"))
            await asyncio.sleep(0.01)
            await tx.append(replace(BASE, ts=float(i), fields={"saw": seen}))
            inside -= 1

    await asyncio.gather(*(worker(i) for i in range(8)))
    assert worst == 1  # one at a time
    rows = await h.query()
    assert sorted(e.fields["saw"] for e in rows) == list(range(8))  # each saw all earlier ones


async def test_different_section_keys_do_not_block_each_other(stores):
    h = stores.history
    async with h.section("g", "alice"):
        async with asyncio.timeout(2):
            async with h.section("g", "bob"):
                pass
