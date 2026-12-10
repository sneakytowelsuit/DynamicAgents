from __future__ import annotations

import asyncio

import pytest

from hollow.core import rbac
from hollow.core.config import ApprovalsConfig
from hollow.core.types import (
    ApprovalState,
    ApproverPolicy,
    InvokeKind,
    InvokeRequest,
    Principal,
)
from hollow.host import Busy, LocalRuntimeClient, NotOwner, SessionNotFound
from hollow.host.stores import decide_and_enqueue
from hollow.server.sessions import ControlPlane, OutboxWorker

from .conftest import pending_outbox

ALICE = Principal("alice", roles=frozenset({"user"}))
BOB = Principal("bob")
DAVE = Principal("dave", roles=frozenset({"director"}))


def msg(sid, prompt, rid, who=ALICE, **kw):
    return InvokeRequest(InvokeKind.MESSAGE, sid, rid, who, prompt=prompt, **kw)


async def types(env, sid):
    return [s.event.type for s in await env.stores.events.since(sid)]


async def test_first_message_creates_session_owned_by_principal(env):
    host, _ = env.host()
    await host.invoke(msg("s1", "hello", "r1"))
    rec = await env.stores.sessions.get("s1")
    assert rec.owner.subject == "alice"
    evs = await env.stores.events.since("s1")
    assert [e.event.type for e in evs] == ["plan", "done"] or evs[0].event.type == "user_prompt"
    assert evs[0].event.data == {"prompt": "hello", "principal": "alice", "continuation": False}
    assert [e.seq for e in evs] == list(range(1, len(evs) + 1))


async def test_duplicate_request_id_is_noop(env):
    host, adapter = env.host()
    await host.invoke(msg("s1", "hi", "r1"))
    n = len(await env.stores.events.since("s1"))
    await host.invoke(msg("s1", "hi", "r1"))
    assert len(await env.stores.events.since("s1")) == n
    assert len(adapter.runs) == 1


async def test_non_owner_rejected_and_continuation_needs_session(env):
    host, _ = env.host()
    await host.invoke(msg("s1", "hi", "r1"))
    with pytest.raises(NotOwner):
        await host.invoke(msg("s1", "hi", "r2", who=BOB))
    with pytest.raises(SessionNotFound):
        await host.invoke(InvokeRequest(InvokeKind.RESUME, "nope", "r3", ALICE))


async def test_lease_busy_then_released(env):
    host, adapter = env.host()
    await host.submit(msg("s1", "slow", "r1"))
    with pytest.raises(Busy):
        await host.submit(msg("s1", "again", "r2"))
    # a rejected-busy request id is not consumed: retry works once idle
    adapter.release.set()
    for _ in range(100):
        if not host.busy:
            break
        await asyncio.sleep(0.01)
    await host.submit(msg("s1", "again", "r2"))
    await asyncio.sleep(0.05)
    assert [r["prompt"] for r in adapter.runs] == ["slow", "again"]


async def test_cold_rehydration_rebuilds_ledger_and_reevaluates_gates(env):
    env.write_skill("tooly", "flag")
    host_a, _ = env.host()
    await host_a.invoke(msg("s1", "load tooly", "r1"))
    assert "skill_loaded" in await types(env, "s1")

    # new process, gate still open: ledger rebuilt from events
    host_b, adapter_b = env.host()
    await host_b.invoke(msg("s1", "tools?", "r2"))
    run = adapter_b.runs[0]
    assert run["extra"]["loaded_skills"] == ["tooly"]
    assert run["extra"]["rehydrated_skills"] == ["tooly"]
    texts = [
        s.event.data["text"] for s in await env.stores.events.since("s1") if s.event.type == "text"
    ]
    assert texts == ["echo permitted=True"]

    # another cold process, but the gate now fails: skill is NOT re-unlocked, model is told
    env.flag["open"] = False
    host_c, adapter_c = env.host()
    await host_c.invoke(msg("s1", "tools?", "r3"))
    assert adapter_c.runs[0]["extra"]["rehydrated_skills"] == []
    assert any("no longer pass" in n for n in adapter_c.runs[0]["notes"])
    texts = [
        s.event.data["text"] for s in await env.stores.events.since("s1") if s.event.type == "text"
    ]
    assert texts[-1] == "echo permitted=False"

    # warm process: no rehydration
    host_c2_runs = len(adapter_c.runs)
    await host_c.invoke(msg("s1", "tools?", "r4"))
    assert "loaded_skills" not in adapter_c.runs[host_c2_runs]["extra"]


async def test_skill_digest_change_invalidates_granted_approval_across_cold_start(env):
    env.write_skill("gated", "needs_ok", body="v1")
    host, _ = env.host()
    await host.invoke(msg("s1", "load gated", "r1"))
    (a,) = await env.stores.approvals.list_for_session("s1")
    assert a.skill_digest
    await decide_and_enqueue(
        env.stores, a.id, DAVE, granted=True, hierarchy=env.config.rbac.hierarchy()
    )
    host2, _ = env.host()
    await host2.invoke(msg("s1", "load gated", "r2"))
    assert "skill_loaded" in await types(env, "s1")

    env.write_skill("gated", "needs_ok", body="v2 EDITED")  # skill changes while approved
    host3, _ = env.host()
    await host3.invoke(msg("s1", "load gated", "r3"))
    pend = [
        x
        for x in await env.stores.approvals.list_for_session("s1")
        if x.state is ApprovalState.REQUESTED
    ]
    assert len(pend) == 1 and "skill changed" in pend[0].reason
    assert pend[0].skill_digest != a.skill_digest


async def test_approval_outbox_resumes_as_owner_without_user_token(env):
    env.write_skill("gated", "needs_ok")
    host, adapter = env.host()
    await host.invoke(msg("s1", "load gated", "r1", user_token="tok-alice"))
    assert adapter.runs[0]["extra"]["user_token"] == "tok-alice"
    (a,) = await env.stores.approvals.list_for_session("s1")

    cp = ControlPlane(
        env.stores,
        LocalRuntimeClient(host),
        env.config.rbac.hierarchy(),
        approvals_config=ApprovalsConfig(summary_review="optional"),
    )
    await cp.ensure_summaries()  # approvers only see approvals that have a released summary
    out = await cp.decide(DAVE, a.id, True, "lgtm")
    assert out["state"] == "granted"
    assert [m["topic"] for m in await pending_outbox(env.stores)] == ["resume"]
    assert "approval_decided" in await types(env, "s1")

    worker = OutboxWorker(env.stores, LocalRuntimeClient(host))
    assert await worker.run_once() == 1
    for _ in range(100):
        if not host.busy:
            break
        await asyncio.sleep(0.01)
    resumed = adapter.runs[-1]
    assert resumed["principal"] == "alice"  # the owner, never the approver
    assert resumed["extra"]["user_token"] is None
    assert resumed["extra"]["continuation"] is True
    assert any("not present" in n for n in resumed["notes"])
    assert "granted by dave" in resumed["prompt"]
    assert await pending_outbox(env.stores) == []
    # redelivery is idempotent
    await host.invoke(
        InvokeRequest(
            InvokeKind.APPROVAL_DECIDED, "s1", f"approval:{a.id}", ALICE, approval_id=a.id
        )
    )
    assert len(adapter.runs) == 2


async def test_outbox_retries_when_session_busy(env):
    env.write_skill("gated", "needs_ok")
    host, adapter = env.host()
    await host.invoke(msg("s1", "load gated", "r1"))
    (a,) = await env.stores.approvals.list_for_session("s1")
    cp = ControlPlane(
        env.stores,
        LocalRuntimeClient(host),
        env.config.rbac.hierarchy(),
        approvals_config=ApprovalsConfig(summary_review="optional"),
    )
    await cp.ensure_summaries()
    await cp.decide(DAVE, a.id, True, None)
    await host.submit(msg("s1", "slow", "r2"))  # session busy
    worker = OutboxWorker(env.stores, LocalRuntimeClient(host), max_backoff_s=0.01)
    await worker.run_once()
    assert len(await pending_outbox(env.stores)) == 1  # not lost
    adapter.release.set()
    await asyncio.sleep(0.1)
    await asyncio.sleep(0.05)
    await worker.run_once()
    await asyncio.sleep(0.1)
    assert await pending_outbox(env.stores) == []
    assert adapter.runs[-1]["principal"] == "alice"


async def test_rejected_approval_does_not_run_model(env):
    env.write_skill("gated", "needs_ok")
    host, adapter = env.host()
    await host.invoke(msg("s1", "load gated", "r1"))
    (a,) = await env.stores.approvals.list_for_session("s1")
    await rbac.decide(
        env.stores.approvals,
        a.id,
        DAVE,
        granted=False,
        hierarchy=env.config.rbac.hierarchy(),
        note="no way",
    )
    await host.invoke(
        InvokeRequest(InvokeKind.APPROVAL_DECIDED, "s1", "approval:x", ALICE, approval_id=a.id)
    )
    assert len(adapter.runs) == 1
    evs = [s.event for s in await env.stores.events.since("s1")]
    assert (
        evs[-2].type == "text"
        and "rejected" in evs[-2].data["text"]
        and "no way" in evs[-2].data["text"]
    )
    assert evs[-1].type == "done" and evs[-1].data["model_run"] is False


async def test_sweeper_expires_requested_approvals_and_tells_the_session(env):
    import time

    host, _ = env.host()
    await host.invoke(msg("s1", "hello", "r1"))
    a = await env.stores.approvals.request(
        session_id="s1", skill="x", gate="g", reason="r", requested_by="alice",
        approvers=ApproverPolicy(min_level="admin"), expires_at=time.time() - 1,
    )  # fmt: skip
    cp = ControlPlane(env.stores, LocalRuntimeClient(host), env.config.rbac.hierarchy())
    assert [x.id for x in await cp.sweep_expired()] == [a.id]
    last = (await env.stores.events.since("s1"))[-1].event
    assert last.type == "approval_decided" and last.data["state"] == "expired"
    assert last.data["granted"] is False and last.data["approval_id"] == a.id
    assert await cp.sweep_expired() == []
