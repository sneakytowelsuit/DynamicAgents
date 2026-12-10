"""A notification outlives the process that delivered it: a brand-new ControlPlane over the same
database (a restart, or another API replica) still lists it as unread, and only its recipient can
read it. Runs on both backends (memory 'restart' = a second ControlPlane over the same stores)."""

from __future__ import annotations

import time

import pytest

from hollow.core.config import HollowConfig
from hollow.core.types import ApproverPolicy, Principal
from hollow.server.sessions import ControlPlane
from hollow.store import Stores, open_stores

DAVE = Principal("dave", roles=frozenset({"director"}))
BOB = Principal("bob", roles=frozenset({"director"}))


def plane(stores: Stores) -> ControlPlane:
    return ControlPlane(stores, None, HollowConfig().rbac.hierarchy())  # type: ignore[arg-type]


async def test_unread_survives_restart_and_stays_private(
    stores: Stores, backend: str, request: pytest.FixtureRequest
) -> None:
    a = await stores.approvals.request(
        session_id="s", skill="deploy", gate="g", reason="r", requested_by="alice",
        approvers=ApproverPolicy(min_level="director"),
    )  # fmt: skip
    await stores.approvals.set_reminder(a.id, approver="dave", remind_at=time.time() - 1)
    assert await plane(stores).deliver_reminders() == 1

    second = stores
    reopened = None
    if backend == "postgres":  # a fresh process: new pool, new stores, same database
        reopened = second = await open_stores(request.getfixturevalue("pg_dsn"))
    try:
        cp = plane(second)
        (n,) = await cp.notifications(DAVE, unread_only=True)
        assert n["approval_id"] == a.id and n["read_at"] is None
        assert await cp.notifications(BOB) == []
        assert await cp.mark_notifications_read(BOB, [n["id"]]) == 0
        assert await cp.deliver_reminders() == 0  # nothing is delivered twice by the new process
        assert await cp.mark_notifications_read(DAVE, [n["id"]]) == 1
        assert await plane(stores).notifications(DAVE, unread_only=True) == []
    finally:
        if reopened is not None:
            await reopened.aclose()
