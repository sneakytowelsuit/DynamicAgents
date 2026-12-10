"""Role-addressed notifications (`recipient = "role:<name>"`) over both store backends: routing by
recipient set, per-viewer read state, isolation, dedupe, resolution and the live feed."""

from __future__ import annotations

import asyncio
import time

import pytest

from hollow.core.types import Notification
from hollow.store import Stores

ALICE_SET = {"alice", "role:admin", "role:manager", "role:user"}  # an admin (expanded levels)
DAVE_SET = {"dave", "role:admin", "role:manager", "role:user"}  # another admin
BOB_SET = {"bob", "role:user"}  # not an admin


def note(recipient: str, key: str | None = None, **kw) -> Notification:
    args = dict(
        id=f"n-{time.monotonic_ns()}", recipient=recipient, type="skill_update",
        data={"source": "s", "skill": "k"}, created_at=time.time(), dedupe_key=key,
    )  # fmt: skip
    args.update(kw)
    return Notification(**args)  # type: ignore[arg-type]


async def test_role_notification_is_routed_by_recipient_set(stores: Stores) -> None:
    r = await stores.notifications.add(note("role:admin", "r"))
    assert r
    assert [n.id for n in await stores.notifications.list("alice", ALICE_SET)] == [r.id]
    assert [n.id for n in await stores.notifications.list("dave", DAVE_SET)] == [r.id]
    assert await stores.notifications.list("bob", BOB_SET) == []  # isolation
    assert await stores.notifications.list("bob", {"bob"}) == []
    mine = await stores.notifications.add(note("alice", "m"))  # subject-addressed: only alice
    assert mine
    assert {n.id for n in await stores.notifications.list("alice", ALICE_SET)} == {r.id, mine.id}
    assert [n.id for n in await stores.notifications.list("dave", DAVE_SET)] == [r.id]


async def test_role_notification_read_state_is_per_viewer(stores: Stores) -> None:
    r = await stores.notifications.add(note("role:admin", "r"))
    assert r
    assert await stores.notifications.mark_read("bob", BOB_SET, [r.id], at=1.0) == 0  # not his
    assert await stores.notifications.mark_read("alice", ALICE_SET, [r.id], at=2.0) == 1
    assert await stores.notifications.mark_read("alice", ALICE_SET, [r.id], at=3.0) == 0
    (a,) = await stores.notifications.list("alice", ALICE_SET)
    (d,) = await stores.notifications.list("dave", DAVE_SET)
    assert a.read_at == 2.0 and d.read_at is None  # dave's own state is untouched
    assert await stores.notifications.list("alice", ALICE_SET, unread_only=True) == []
    unread = await stores.notifications.list("dave", DAVE_SET, unread_only=True)
    assert [n.id for n in unread] == [r.id]
    assert await stores.notifications.mark_read("dave", DAVE_SET, None, at=4.0) == 1  # all
    assert (await stores.notifications.list("dave", DAVE_SET))[0].read_at == 4.0
    assert (await stores.notifications.list("alice", ALICE_SET))[0].read_at == 2.0


async def test_role_notification_dedupes_and_resolves_for_everyone(stores: Stores) -> None:
    key = "review:a1:role:admin"
    assert await stores.notifications.add(note("role:admin", key, approval_id="a1"))
    assert await stores.notifications.add(note("role:admin", key)) is None
    assert await stores.notifications.resolve(approval_id="a1", at=9.0) == 1
    assert await stores.notifications.list("alice", ALICE_SET) == []
    assert await stores.notifications.list("dave", DAVE_SET) == []
    assert len(await stores.notifications.list("dave", DAVE_SET, include_resolved=True)) == 1


async def test_subscribe_routes_role_notifications_to_every_holder(stores: Stores) -> None:
    alice = stores.notifications.subscribe(ALICE_SET)
    dave = stores.notifications.subscribe(DAVE_SET)
    bob = stores.notifications.subscribe(BOB_SET)
    for s in (alice, dave, bob):
        await s.start()
    r = await stores.notifications.add(note("role:admin", "r"))
    assert r
    assert (await asyncio.wait_for(anext(alice), 5)).id == r.id
    assert (await asyncio.wait_for(anext(dave), 5)).id == r.id
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(anext(bob), 0.3)
    for s in (alice, dave, bob):
        await s.aclose()
