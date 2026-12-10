"""Approvals v2 conformance: new Approval fields, summaries, deadlines, reminders, standing
approvals and delayed outbox delivery, over both backends."""

from __future__ import annotations

import asyncio
import time

import pytest

from hollow.core.types import ApprovalState, ApproverPolicy, StandingApproval
from hollow.store import Stores

pytestmark = pytest.mark.asyncio

POL = ApproverPolicy(roles=frozenset({"rm"}), min_level="director")


async def req(stores: Stores, **kw):
    args = dict(
        session_id="s", skill="deploy", gate="release", reason="r", requested_by="alice",
        approvers=POL,
    )  # fmt: skip
    args.update(kw)
    return await stores.approvals.request(**args)


async def test_v2_fields_roundtrip_and_defaults(stores: Stores) -> None:
    plain = await req(stores, gate="plain")
    assert plain.shared is True and plain.summary is None and plain.supersedes is None
    now = time.time()
    a = await req(
        stores,
        decision_deadline=now + 50,
        justification="it is urgent",
        summary="Wants to deploy.",
        summary_source="model",
        shared=False,
        supersedes="old",
    )
    got = await stores.approvals.get(a.id)
    assert got == a
    assert (a.decision_deadline, a.justification, a.summary, a.summary_source, a.shared) == (
        now + 50, "it is urgent", "Wants to deploy.", "model", False,
    )  # fmt: skip
    assert a.supersedes == "old"
    # idempotent while REQUESTED: the existing row (with its fields) comes back
    assert (await req(stores, summary="other")).id == a.id


async def test_decide_v2_fields(stores: Stores) -> None:
    a = await req(stores)
    eff, exp = time.time() + 60, time.time() + 600
    d = await stores.approvals.decide(
        a.id, granted=True, decided_by="dave", effective_at=eff, expires_at=exp, via_standing="st1"
    )
    assert d.state is ApprovalState.GRANTED
    assert (d.effective_at, d.expires_at, d.via_standing) == (eff, exp, "st1")
    # without expires_at the request-time value is kept
    b = await req(stores, gate="g2", expires_at=123.0)
    assert (await stores.approvals.decide(b.id, granted=True, decided_by="d")).expires_at == 123.0


async def test_expire_due_uses_decision_deadline(stores: Stores) -> None:
    now = time.time()
    # decision_deadline wins over expires_at
    by_deadline = await req(stores, gate="a", decision_deadline=now - 1, expires_at=now + 999)
    keeps = await req(stores, gate="b", decision_deadline=now + 999, expires_at=now - 1)
    legacy = await req(stores, gate="c", expires_at=now - 1)  # pre-v2 row: expires_at fallback
    expired = await stores.approvals.expire_due(now)
    assert {a.id for a in expired} == {by_deadline.id, legacy.id}
    assert all(a.state is ApprovalState.EXPIRED for a in expired)
    assert (await stores.approvals.get(keeps.id)).state is ApprovalState.REQUESTED  # type: ignore[union-attr]


async def test_update_summary_only_while_requested(stores: Stores) -> None:
    a = await req(stores, shared=False)
    u = await stores.approvals.update_summary(a.id, summary="S", source="requester", shared=True)
    assert (u.summary, u.summary_source, u.shared) == ("S", "requester", True)
    assert (await stores.approvals.get(a.id)) == u
    await stores.approvals.decide(a.id, granted=False, decided_by="d")
    with pytest.raises(ValueError):
        await stores.approvals.update_summary(a.id, summary="x", source="model", shared=True)
    with pytest.raises(KeyError):
        await stores.approvals.update_summary("nope", summary="x", source="model", shared=True)


async def test_extend_deadline(stores: Stores) -> None:
    now = time.time()
    a = await req(stores, decision_deadline=now + 100)
    e = await stores.approvals.extend_deadline(a.id, deadline=now + 500, by="dave")
    assert e.decision_deadline == now + 500
    with pytest.raises(ValueError):  # must move later
        await stores.approvals.extend_deadline(a.id, deadline=now + 400, by="dave")
    with pytest.raises(KeyError):
        await stores.approvals.extend_deadline("nope", deadline=now + 900, by="dave")
    await stores.approvals.decide(a.id, granted=True, decided_by="d")
    with pytest.raises(ValueError):
        await stores.approvals.extend_deadline(a.id, deadline=now + 900, by="dave")


async def test_reminders_replace_and_deliver_once(stores: Stores) -> None:
    a = await req(stores)
    now = time.time()
    await stores.approvals.set_reminder(a.id, approver="dave", remind_at=now + 100)
    await stores.approvals.set_reminder(a.id, approver="dave", remind_at=now - 5)  # replaces
    await stores.approvals.set_reminder(a.id, approver="erin", remind_at=now + 100)
    due = await stores.approvals.due_reminders(now)
    assert [(x, y) for x, y, _ in due] == [(a.id, "dave")]
    assert await stores.approvals.due_reminders(now) == []  # delivered once
    later = await stores.approvals.due_reminders(now + 200)
    assert [(x, y) for x, y, _ in later] == [(a.id, "erin")]
    with pytest.raises(KeyError):
        await stores.approvals.set_reminder("nope", approver="x", remind_at=now)


async def test_outbox_not_before(stores: Stores) -> None:
    ob = stores.outbox
    await ob.enqueue("resume", "later", {"i": 1}, dedupe_key="k1", not_before=time.time() + 0.4)
    await ob.enqueue("resume", "now", {"i": 2}, dedupe_key="k2", not_before=time.time() - 10)
    await ob.enqueue("resume", "plain", {"i": 3}, dedupe_key="k3")
    got = await ob.claim("resume", 10, 30)
    assert sorted(m.key for m in got) == ["now", "plain"]
    assert await ob.claim("resume", 10, 30) == []  # "later" not yet
    await asyncio.sleep(0.5)
    (m,) = await ob.claim("resume", 10, 30)
    assert m.key == "later" and m.attempts == 1


async def test_decide_and_enqueue_scheduled(stores: Stores) -> None:
    a = await req(stores)
    eff = time.time() + 0.4
    d = await stores.decide_and_enqueue(
        a.id, granted=True, decided_by="dave", topic="resume", key="s",
        payload={"approval_id": a.id}, dedupe_key=f"approval:{a.id}",
        effective_at=eff, expires_at=eff + 100, not_before=eff,
    )  # fmt: skip
    assert d.effective_at == eff and d.expires_at == eff + 100
    assert await stores.outbox.claim("resume", 5, 30) == []
    await asyncio.sleep(0.5)
    assert len(await stores.outbox.claim("resume", 5, 30)) == 1


def standing(**kw) -> StandingApproval:
    args = dict(
        id="st1", requester="alice", gate="release", skill=None, created_by="dave",
        starts_at=100.0, ends_at=200.0, note="n",
    )  # fmt: skip
    args.update(kw)
    return StandingApproval(**args)  # type: ignore[arg-type]


async def test_standing_roundtrip_and_window(stores: Stores) -> None:
    st = stores.standing
    s = await st.create(standing())
    assert s == standing() and await st.get("st1") == s
    assert (await st.create(standing(note="other"))).note == "n"  # idempotent on id
    f = dict(requester="alice", gate="release", skill="deploy")
    assert (await st.find_active(**f, now=150.0)).id == "st1"  # type: ignore[union-attr]
    assert await st.find_active(**f, now=99.0) is None
    assert await st.find_active(**f, now=200.0) is None  # ends_at exclusive
    assert await st.find_active(requester="bob", gate="release", skill="deploy", now=150.0) is None
    assert await st.find_active(requester="alice", gate="other", skill="deploy", now=150.0) is None


async def test_standing_specificity_and_revoke(stores: Stores) -> None:
    st = stores.standing
    await st.create(standing(id="wide", skill=None, ends_at=900.0))
    await st.create(standing(id="narrow", skill="deploy", ends_at=300.0))
    f = dict(requester="alice", gate="release")
    assert (await st.find_active(**f, skill="deploy", now=150.0)).id == "narrow"  # type: ignore[union-attr,arg-type]
    assert (await st.find_active(**f, skill="other", now=150.0)).id == "wide"  # type: ignore[union-attr,arg-type]
    r = await st.revoke("narrow", by="erin", at=160.0)
    assert (r.revoked_at, r.revoked_by) == (160.0, "erin") and not r.active(170.0)
    assert (await st.revoke("narrow", by="zed", at=999.0)).revoked_by == "erin"  # first wins
    assert (await st.find_active(**f, skill="deploy", now=170.0)).id == "wide"  # type: ignore[union-attr,arg-type]
    with pytest.raises(KeyError):
        await st.revoke("nope", by="x", at=1.0)


async def test_standing_list_filters(stores: Stores) -> None:
    st = stores.standing
    await st.create(standing(id="a", created_by="dave"))
    await st.create(standing(id="b", created_by="erin", ends_at=120.0))
    await st.create(standing(id="c", created_by="dave", ends_at=900.0))
    await st.revoke("c", by="dave", at=110.0)
    assert [s.id for s in await st.list()] == ["a", "b", "c"]
    assert [s.id for s in await st.list(created_by="dave")] == ["a", "c"]
    assert [s.id for s in await st.list(active_at=150.0)] == ["a"]
    assert [s.id for s in await st.list(created_by="erin", active_at=110.0)] == ["b"]
