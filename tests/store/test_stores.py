# ruff: noqa: E501
"""Conformance suite: identical behaviour required of the memory and Postgres stores."""

from __future__ import annotations

import asyncio
import contextlib
import time

import pytest

from hollow.core.types import (
    ApprovalState,
    ApproverPolicy,
    HollowEvent,
    Policy,
    Principal,
    SessionRecord,
)
from hollow.store import Stores

pytestmark = pytest.mark.asyncio


def ev(sid: str, i: int = 0, type_: str = "text") -> HollowEvent:
    return HollowEvent(type=type_, session_id=sid, request_id=f"r{i}", data={"i": i})  # type: ignore[arg-type]


async def collect(agen, n: int, within: float = 5.0):
    out = []

    async def run() -> None:
        async for x in agen:
            out.append(x)
            if len(out) >= n:
                return

    await asyncio.wait_for(run(), within)
    await agen.aclose()
    return out


# ------------------------------------------------------------------ sessions


async def test_session_roundtrip_and_idempotent_create(stores: Stores) -> None:
    owner = Principal(subject="alice", name="Alice", roles=frozenset({"user", "dba"}))
    rec = SessionRecord(
        id="s1", owner=owner, title="t", created_at=1.5,
        policy=Policy(deny_skills=("x",), client_hints={"k": 1}),
    )  # fmt: skip
    assert await stores.sessions.create(rec) == rec
    again = await stores.sessions.create(
        SessionRecord(id="s1", owner=owner, title="other", created_at=9)
    )
    assert again.title == "t"  # first write wins
    got = await stores.sessions.get("s1")
    assert (
        got is not None
        and got.owner.roles == {"user", "dba"}
        and got.policy.client_hints == {"k": 1}
    )
    assert await stores.sessions.get("nope") is None
    await stores.sessions.create(
        SessionRecord(id="s2", owner=Principal("bob"), title="b", created_at=2)
    )
    assert [r.id for r in await stores.sessions.list_for_owner("alice")] == ["s1"]


async def test_set_harness_merges_and_unknown_raises(stores: Stores) -> None:
    await stores.sessions.create(
        SessionRecord(id="s", owner=Principal("a"), title="", created_at=0)
    )
    await stores.sessions.set_harness("s", "claude_sdk_session", "abc")
    await stores.sessions.set_harness("s", "other", {"n": 1})
    rec = await stores.sessions.get("s")
    assert rec is not None and rec.harness == {"claude_sdk_session": "abc", "other": {"n": 1}}
    with pytest.raises(KeyError):
        await stores.sessions.set_harness("missing", "k", 1)


async def test_claim_request_idempotency(stores: Stores) -> None:
    assert await stores.sessions.claim_request("s", "r1") is True
    assert await stores.sessions.claim_request("s", "r1") is False
    assert await stores.sessions.claim_request("s", "r2") is True
    assert await stores.sessions.claim_request("other", "r1") is True
    results = await asyncio.gather(*(stores.sessions.claim_request("s", "race") for _ in range(10)))
    assert results.count(True) == 1


# ------------------------------------------------------------------ events


async def test_seq_monotonic_under_concurrent_appends(stores: Stores) -> None:
    stored = await asyncio.gather(*(stores.events.append(ev("s", i)) for i in range(60)))
    assert sorted(s.seq for s in stored) == list(range(1, 61))  # no gaps, no dupes
    rows = await stores.events.since("s")
    assert [r.seq for r in rows] == list(range(1, 61))
    assert (await stores.events.append(ev("other"))).seq == 1  # per-session counters
    assert [r.seq for r in await stores.events.since("s", after_seq=55)] == [56, 57, 58, 59, 60]
    assert len(await stores.events.since("s", limit=3)) == 3
    assert rows[0].event.data == {"i": rows[0].event.data["i"]}


async def test_tail_replays_then_follows(stores: Stores) -> None:
    for i in range(3):
        await stores.events.append(ev("s", i))
    task = asyncio.create_task(collect(stores.events.tail("s", after_seq=1), 4))
    await asyncio.sleep(0.2)
    assert not task.done()  # replayed 2, now waiting for live ones
    await stores.events.append(ev("s", 3))
    await stores.events.append(ev("s", 4))
    got = await task
    assert [g.seq for g in got] == [2, 3, 4, 5]


async def test_tail_handoff_no_gaps_with_concurrent_writer(stores: Stores) -> None:
    """Writer appends continuously while a tail starts mid-stream: tail sees every seq once."""
    total = 120

    async def writer() -> None:
        for i in range(total):
            await stores.events.append(ev("s", i))
            if i % 10 == 0:
                await asyncio.sleep(0)

    w = asyncio.create_task(writer())
    await asyncio.sleep(0.01)
    got = await collect(stores.events.tail("s"), total, within=15)
    await w
    assert [g.seq for g in got] == list(range(1, total + 1))


async def test_tail_follows_appends_from_another_connection(stores: Stores, backend: str) -> None:
    """Postgres: a second, independent store instance (own pool/connections, like another
    process) appends; the first one's tail must see it via LISTEN/NOTIFY."""
    writer_events = stores.events
    cleanup: contextlib.AsyncExitStack | None = None
    if backend == "postgres":
        from hollow.store import open_stores

        pool = stores.sessions._pool  # type: ignore[attr-defined]
        dsn = pool._connect_args[0] if pool._connect_args else None  # noqa: SLF001
        cleanup = contextlib.AsyncExitStack()
        other = await cleanup.enter_async_context(open_stores(dsn))
        writer_events = other.events
    try:
        task = asyncio.create_task(collect(stores.events.tail("x"), 3))
        await asyncio.sleep(0.2)
        for i in range(3):
            await writer_events.append(ev("x", i))
        assert [g.seq for g in await task] == [1, 2, 3]
    finally:
        if cleanup:
            await cleanup.aclose()


# ------------------------------------------------------------------ approvals


async def request(stores: Stores, **kw):
    args = dict(
        session_id="s", skill="deploy", gate="release", reason="why", requested_by="frank",
        approvers=ApproverPolicy(roles=frozenset({"release-manager"}), min_level="director"),
        skill_digest="sha256:abc",
    )  # fmt: skip
    args.update(kw)
    return await stores.approvals.request(**args)


async def test_approval_request_idempotent_while_requested(stores: Stores) -> None:
    a = await request(stores, expires_at=time.time() + 100)
    assert a.state is ApprovalState.REQUESTED and a.skill_digest == "sha256:abc"
    assert a.created_at is not None and a.expires_at is not None
    assert a.approvers.roles == {"release-manager"} and a.approvers.min_level == "director"
    b = await request(stores, reason="again")
    assert b.id == a.id
    ids = {x.id for x in await asyncio.gather(*(request(stores) for _ in range(8)))}
    assert ids == {a.id}
    # different gate / skill / session / global (skill=None) are separate approvals
    c = await request(stores, gate="other")
    n1 = await request(stores, skill=None)
    n2 = await request(stores, skill=None)
    assert len({a.id, c.id, n1.id}) == 3 and n1.id == n2.id
    # after a decision a new request opens a fresh approval; find returns the most recent
    d = await stores.approvals.decide(a.id, granted=False, decided_by="dave", note="no")
    assert d.state is ApprovalState.REJECTED and d.decided_by == "dave" and d.note == "no"
    e = await request(stores)
    assert e.id != a.id and e.state is ApprovalState.REQUESTED
    found = await stores.approvals.find(session_id="s", skill="deploy", gate="release")
    assert found is not None and found.id == e.id
    assert await stores.approvals.find(session_id="s", skill="zzz", gate="release") is None


async def test_approval_decide_errors_and_lists(stores: Stores) -> None:
    a = await request(stores)
    await request(stores, session_id="t", gate="g2")
    assert {x.session_id for x in await stores.approvals.list_pending()} == {"s", "t"}
    assert [x.id for x in await stores.approvals.list_for_session("s")] == [a.id]
    granted = await stores.approvals.decide(a.id, granted=True, decided_by="erin")
    assert granted.state is ApprovalState.GRANTED
    assert (await stores.approvals.get(a.id)) == granted
    with pytest.raises(ValueError):
        await stores.approvals.decide(a.id, granted=False, decided_by="erin")
    with pytest.raises(KeyError):
        await stores.approvals.decide("nope", granted=True, decided_by="erin")
    assert [x.session_id for x in await stores.approvals.list_pending()] == ["t"]
    assert await stores.approvals.get("nope") is None


async def test_expire_due(stores: Stores) -> None:
    now = time.time()
    soon = await request(stores, gate="a", expires_at=now - 1)
    later = await request(stores, gate="b", expires_at=now + 1000)
    never = await request(stores, gate="c")
    granted = await request(stores, gate="d", expires_at=now - 1)
    await stores.approvals.decide(granted.id, granted=True, decided_by="x")
    expired = await stores.approvals.expire_due(now)
    assert [a.id for a in expired] == [soon.id]
    assert expired[0].state is ApprovalState.EXPIRED
    assert (await stores.approvals.get(soon.id)).state is ApprovalState.EXPIRED  # type: ignore[union-attr]
    assert (await stores.approvals.get(granted.id)).state is ApprovalState.GRANTED  # type: ignore[union-attr]
    assert {a.id for a in await stores.approvals.list_pending()} == {later.id, never.id}
    assert await stores.approvals.expire_due(now) == []
    with pytest.raises(ValueError):
        await stores.approvals.decide(soon.id, granted=True, decided_by="x")


# ------------------------------------------------------------------ transcripts


async def test_transcript_dedupe_and_order(stores: Stores) -> None:
    assert await stores.transcripts.load("s", "main") is None
    await stores.transcripts.append("s", "main", [{"uuid": "a", "n": 1}, {"n": 2}])
    await stores.transcripts.append(
        "s", "main", [{"uuid": "a", "n": 99}, {"uuid": "b", "n": 3}, {"n": 2}]
    )
    await stores.transcripts.append("s", "sub", [{"uuid": "a", "n": 7}])  # other key: no dedupe
    assert await stores.transcripts.load("s", "main") == [
        {"uuid": "a", "n": 1}, {"n": 2}, {"uuid": "b", "n": 3}, {"n": 2},
    ]  # fmt: skip
    assert await stores.transcripts.load("s", "sub") == [{"uuid": "a", "n": 7}]
    assert await stores.transcripts.load("other", "main") is None


# ------------------------------------------------------------------ lease


async def test_lease_exclusivity_renewal_and_expiry(stores: Stores) -> None:
    assert await stores.leases.acquire("s", "A", 0.3) is True
    assert await stores.leases.acquire("s", "B", 0.3) is False
    assert await stores.leases.acquire("s", "A", 0.3) is True  # holder renews
    assert await stores.leases.acquire("t", "B", 5) is True  # other session independent
    await asyncio.sleep(0.45)  # A "died": never renewed
    assert await stores.leases.acquire("s", "B", 5) is True
    await stores.leases.release("s", "A")  # not the holder: no effect
    assert await stores.leases.acquire("s", "A", 5) is False
    await stores.leases.release("s", "B")
    assert await stores.leases.acquire("s", "A", 5) is True


async def test_lease_race_single_winner(stores: Stores) -> None:
    wins = await asyncio.gather(*(stores.leases.acquire("s", f"h{i}", 5) for i in range(10)))
    assert wins.count(True) == 1


# ------------------------------------------------------------------ outbox


async def test_outbox_dedupe_complete(stores: Stores) -> None:
    ob = stores.outbox
    await ob.enqueue("resume", "s1", {"a": 1}, dedupe_key="k1")
    await ob.enqueue("resume", "s1", {"a": 2}, dedupe_key="k1")  # duplicate: ignored
    await ob.enqueue("resume", "s2", {"a": 3}, dedupe_key="k2")
    await ob.enqueue("other", "s3", {}, dedupe_key="k3")
    msgs = await ob.claim("resume", 10, 30)
    assert [(m.key, m.payload, m.attempts) for m in msgs] == [
        ("s1", {"a": 1}, 1),
        ("s2", {"a": 3}, 1),
    ]
    assert await ob.claim("resume", 10, 30) == []  # leased
    for m in msgs:
        await ob.complete(m.id)
    await ob.enqueue("resume", "s1", {"a": 1}, dedupe_key="k1")  # still deduped after completion
    assert await ob.claim("resume", 10, 0.1) == []


async def test_outbox_lease_lapse_and_retry_delay(stores: Stores) -> None:
    ob = stores.outbox
    await ob.enqueue("resume", "s", {"x": 1}, dedupe_key="k")
    (m,) = await ob.claim("resume", 1, 0.2)
    assert await ob.claim("resume", 1, 0.2) == []
    await asyncio.sleep(0.3)  # worker crashed; visibility timeout lapsed
    (m2,) = await ob.claim("resume", 1, 30)
    assert m2.id == m.id and m2.attempts == 2
    await ob.retry_later(m2.id, "boom", 0.3)
    assert await ob.claim("resume", 1, 30) == []  # delayed
    await asyncio.sleep(0.4)
    (m3,) = await ob.claim("resume", 1, 30)
    assert m3.attempts == 3


async def test_outbox_concurrent_claimers_get_disjoint_messages(stores: Stores) -> None:
    for i in range(20):
        await stores.outbox.enqueue("resume", f"s{i}", {"i": i}, dedupe_key=f"k{i}")
    a, b, c = await asyncio.gather(*(stores.outbox.claim("resume", 8, 30) for _ in range(3)))
    ids = [m.id for m in (*a, *b, *c)]
    assert len(ids) == len(set(ids)) == 20  # nobody got the same message; all were handed out


# ------------------------------------------------------------------ atomic decide + enqueue


async def test_decide_and_enqueue_atomic_success(stores: Stores) -> None:
    a = await request(stores)
    d = await stores.decide_and_enqueue(
        a.id, granted=True, decided_by="dave", topic="resume", key="s",
        payload={"approval_id": a.id}, dedupe_key=f"resume:{a.id}",
    )  # fmt: skip
    assert d.state is ApprovalState.GRANTED
    (m,) = await stores.outbox.claim("resume", 5, 30)
    assert m.payload == {"approval_id": a.id}


async def test_decide_and_enqueue_rolls_back_when_enqueue_fails(stores: Stores) -> None:
    a = await request(stores)
    with pytest.raises(TypeError):
        await stores.decide_and_enqueue(
            a.id, granted=True, decided_by="dave", topic="resume", key="s",
            payload={"bad": {1, 2, 3}}, dedupe_key="k",
        )  # fmt: skip
    after = await stores.approvals.get(a.id)
    assert after is not None and after.state is ApprovalState.REQUESTED  # decision rolled back
    assert await stores.outbox.claim("resume", 5, 30) == []


async def test_decide_and_enqueue_no_outbox_row_when_decide_fails(stores: Stores) -> None:
    a = await request(stores)
    await stores.approvals.decide(a.id, granted=False, decided_by="dave")
    with pytest.raises(ValueError):
        await stores.decide_and_enqueue(
            a.id, granted=True, decided_by="erin", topic="resume", key="s",
            payload={}, dedupe_key="k",
        )  # fmt: skip
    with pytest.raises(KeyError):
        await stores.decide_and_enqueue(
            "nope", granted=True, decided_by="erin", topic="resume", key="s",
            payload={}, dedupe_key="k2",
        )  # fmt: skip
    assert await stores.outbox.claim("resume", 5, 30) == []


# ------------------------------------------------------------------ lifecycle


async def test_open_stores_await_style() -> None:
    from hollow.store import open_stores

    s = await open_stores(None)
    await s.sessions.claim_request("s", "r")
    await s.aclose()
    await s.aclose()  # idempotent


# ------------------------------------------------------------------ audit


def audit_rec(i: int, **kw):
    from hollow.core.types import AuditRecord

    base = dict(
        id=f"a{i}", ts=100.0 + i, session_id="s1", request_id=f"r{i}", server="tickets",
        tool="create_ticket", skill="ticket-desk", requester="alice", acting_as="alice",
        actor="hollow-agent", identity_mode=None,
    )  # fmt: skip
    return AuditRecord(**{**base, **kw})  # type: ignore[arg-type]


async def test_audit_roundtrip_preserves_every_field(stores: Stores) -> None:
    from hollow.core.types import IdentityMode

    rec = audit_rec(
        1, identity_mode=IdentityMode.AGENT_FOR_USER, approval_ids=("ap1", "ap2"),
        approvers=("bob",), token_jti="jti-1", outcome="denied",
        problem={"type": "x", "status": 403, "extra": {"n": [1, 2]}},
        args_digest="sha256:abc", duration_ms=12.5,
    )  # fmt: skip
    await stores.audit.append(rec)
    [got] = await stores.audit.query()
    assert got == rec
    bare = audit_rec(2, skill=None, acting_as=None, actor=None)
    await stores.audit.append(bare)
    assert (await stores.audit.query(session_id="s1"))[-1] == bare


async def test_audit_accepts_every_outcome(stores: Stores) -> None:
    for i, outcome in enumerate(("allowed", "denied", "pending", "error")):
        await stores.audit.append(audit_rec(i, outcome=outcome))
    got = [r.outcome for r in await stores.audit.query()]
    assert sorted(got) == ["allowed", "denied", "error", "pending"]


async def test_audit_filters_order_and_limit(stores: Stores) -> None:
    # appended out of ts order: query still returns ts order
    for i, (sid, who) in [(3, ("s1", "alice")), (1, ("s1", "alice")), (2, ("s2", "bob"))]:
        await stores.audit.append(audit_rec(i, session_id=sid, requester=who))
    assert [r.id for r in await stores.audit.query()] == ["a1", "a2", "a3"]
    assert [r.id for r in await stores.audit.query(session_id="s1")] == ["a1", "a3"]
    assert [r.id for r in await stores.audit.query(requester="bob")] == ["a2"]
    assert [r.id for r in await stores.audit.query(since=102.0)] == ["a2", "a3"]
    assert [r.id for r in await stores.audit.query(session_id="s1", since=103.0)] == ["a3"]
    # limit keeps the newest N, still oldest-first
    assert [r.id for r in await stores.audit.query(limit=2)] == ["a2", "a3"]
    assert await stores.audit.query(session_id="nope") == []


async def test_audit_ties_keep_insertion_order_and_duplicate_id_rejected(stores: Stores) -> None:
    for i in range(3):
        await stores.audit.append(audit_rec(i, id=f"t{i}", ts=500.0))
    assert [r.id for r in await stores.audit.query()] == ["t0", "t1", "t2"]
    with pytest.raises(Exception):  # noqa: B017 (ValueError in memory, UniqueViolation in pg)
        await stores.audit.append(audit_rec(9, id="t0"))
