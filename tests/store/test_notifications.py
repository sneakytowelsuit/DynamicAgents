"""NotificationStore conformance over both backends: dedupe, per-recipient isolation, read and
resolve, atomic reminder delivery (also concurrent), and the live subscription feed."""

from __future__ import annotations

import asyncio
import time

import pytest

from hollow.core.types import ApproverPolicy, Notification
from hollow.store import Stores

POL = ApproverPolicy(roles=frozenset({"rm"}), min_level="director")


def note(recipient: str = "bob", key: str | None = None, **kw) -> Notification:
    args = dict(
        id=f"n-{time.monotonic_ns()}", recipient=recipient, type="waiting_for_user",
        data={"calls": ["mcp__t__x"]}, created_at=time.time(), dedupe_key=key,
    )  # fmt: skip
    args.update(kw)
    return Notification(**args)  # type: ignore[arg-type]


async def req(stores: Stores, **kw):
    args = dict(
        session_id="s", skill="deploy", gate="release", reason="r", requested_by="alice",
        approvers=POL,
    )  # fmt: skip
    args.update(kw)
    return await stores.approvals.request(**args)


async def test_add_dedupes_and_roundtrips(stores: Stores) -> None:
    first = await stores.notifications.add(note(key="k1", session_id="s1", approval_id="a1"))
    assert first is not None and first.data == {"calls": ["mcp__t__x"]}
    assert await stores.notifications.add(note(key="k1")) is None  # same key: no-op
    assert await stores.notifications.add(note()) is not None  # no key: never deduped
    assert await stores.notifications.add(note()) is not None
    got = await stores.notifications.list("bob", {"bob"})
    assert len(got) == 3 and got[0].dedupe_key == "k1" and got[0].session_id == "s1"
    assert got[0].approval_id == "a1" and got[0].read_at is None


async def test_recipient_isolation(stores: Stores) -> None:
    mine = await stores.notifications.add(note("alice", "a"))
    theirs = await stores.notifications.add(note("bob", "b"))
    assert mine and theirs
    assert [n.id for n in await stores.notifications.list("alice", {"alice"})] == [mine.id]
    assert (
        await stores.notifications.mark_read("alice", {"alice"}, [theirs.id], at=1.0) == 0
    )  # not hers
    assert await stores.notifications.mark_read("alice", {"alice"}, None, at=1.0) == 1
    assert [n.read_at for n in await stores.notifications.list("bob", {"bob"})] == [None]


async def test_mark_read_and_unread_filter(stores: Stores) -> None:
    a = await stores.notifications.add(note(key="1"))
    b = await stores.notifications.add(note(key="2"))
    assert a and b
    assert await stores.notifications.mark_read("bob", {"bob"}, [a.id], at=5.0) == 1
    assert await stores.notifications.mark_read("bob", {"bob"}, [a.id], at=6.0) == 0  # already read
    assert [n.id for n in await stores.notifications.list("bob", {"bob"}, unread_only=True)] == [
        b.id
    ]
    assert len(await stores.notifications.list("bob", {"bob"})) == 2  # read ones are kept
    assert (await stores.notifications.list("bob", {"bob"}))[0].read_at == 5.0


async def test_resolve_filters(stores: Stores) -> None:
    await stores.notifications.add(note("bob", "1", approval_id="a1", type="reminder"))
    await stores.notifications.add(note("carol", "2", approval_id="a1", type="reminder"))
    await stores.notifications.add(note("bob", "3", approval_id="a2", type="reminder"))
    await stores.notifications.add(note("bob", "4", session_id="s9"))
    assert await stores.notifications.resolve(approval_id="a1", at=9.0) == 2
    assert await stores.notifications.resolve(approval_id="a1", at=9.0) == 0  # idempotent
    assert await stores.notifications.resolve(session_id="s9", type="reminder", at=9.0) == 0
    assert await stores.notifications.resolve(session_id="s9", type="waiting_for_user", at=9.0) == 1
    assert [n.dedupe_key for n in await stores.notifications.list("bob", {"bob"})] == ["3"]
    both = await stores.notifications.list("bob", {"bob"}, include_resolved=True)
    assert len(both) == 3 and sorted(n.dedupe_key for n in both if n.resolved_at) == ["1", "4"]
    with pytest.raises(ValueError):
        await stores.notifications.resolve(at=1.0)


async def test_deliver_due_reminders(stores: Stores) -> None:
    now = time.time()
    a = await req(stores)
    done = await req(stores, session_id="s2")
    await stores.approvals.decide(done.id, granted=True, decided_by="d")
    await stores.approvals.set_reminder(a.id, approver="dave", remind_at=now - 5)
    await stores.approvals.set_reminder(a.id, approver="erin", remind_at=now + 500)
    await stores.approvals.set_reminder(done.id, approver="dave", remind_at=now - 5)  # settled
    n = await stores.notifications.deliver_due_reminders(now, stores.approvals)
    assert n == 1
    (r,) = await stores.notifications.list("dave", {"dave"})
    assert r.type == "reminder" and r.approval_id == a.id and r.session_id == "s"
    assert r.dedupe_key == f"reminder:{a.id}:dave:{r.data['remind_at']!r}"
    assert r.data["skill"] == "deploy" and r.data["gate"] == "release"
    assert await stores.notifications.list("erin", {"erin"}) == []  # not due yet
    assert await stores.notifications.deliver_due_reminders(now, stores.approvals) == 0
    assert await stores.approvals.list_reminders("dave") == {}  # claimed rows are gone
    assert await stores.notifications.deliver_due_reminders(now + 600, stores.approvals) == 1
    assert len(await stores.notifications.list("erin", {"erin"})) == 1


async def test_redelivery_of_same_reminder_is_a_noop(stores: Stores) -> None:
    now = time.time()
    a = await req(stores)
    await stores.approvals.set_reminder(a.id, approver="dave", remind_at=now - 5)
    assert await stores.notifications.deliver_due_reminders(now, stores.approvals) == 1
    await stores.approvals.set_reminder(a.id, approver="dave", remind_at=now - 5)  # same time
    assert await stores.notifications.deliver_due_reminders(now, stores.approvals) == 0
    assert len(await stores.notifications.list("dave", {"dave"})) == 1


async def test_concurrent_delivery_makes_each_reminder_once(stores: Stores) -> None:
    now = time.time()
    total = 12
    for i in range(total):
        a = await req(stores, session_id=f"s{i}")
        await stores.approvals.set_reminder(a.id, approver="dave", remind_at=now - 5 - i)
    counts = await asyncio.gather(
        *(stores.notifications.deliver_due_reminders(now, stores.approvals) for _ in range(8))
    )
    assert sum(counts) == total
    got = await stores.notifications.list("dave", {"dave"})
    assert len(got) == total and len({n.dedupe_key for n in got}) == total


async def test_subscribe_is_live_and_scoped(stores: Stores) -> None:
    sub = stores.notifications.subscribe({"bob"})
    other = stores.notifications.subscribe({"carol"})
    await sub.start()
    await other.start()
    await stores.notifications.add(note("alice", "x"))  # nobody listens
    mine = await stores.notifications.add(note("bob", "y"))
    assert mine
    got = await asyncio.wait_for(anext(sub), 5)
    assert got.id == mine.id and got.recipient == "bob"
    with pytest.raises(TimeoutError):  # carol never sees bob's or alice's
        await asyncio.wait_for(anext(other), 0.3)
    await sub.aclose()
    await other.aclose()


async def test_resolution_is_pushed_live(stores: Stores) -> None:
    sub = stores.notifications.subscribe({"bob"})
    await sub.start()
    added = await stores.notifications.add(note("bob", "r1", approval_id="ap-9"))
    assert added
    assert (await asyncio.wait_for(anext(sub), 5)).resolved_at is None
    assert await stores.notifications.resolve(approval_id="ap-9", at=time.time()) == 1
    got = await asyncio.wait_for(anext(sub), 5)
    assert got.id == added.id and got.resolved_at is not None
    await sub.aclose()
