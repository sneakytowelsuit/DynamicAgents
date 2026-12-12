"""SEP-2663 tasks + SEP-2848 out-of-band approval at the gateway: a gated call from a client that
declared the tasks extension becomes a durable task; a decision re-evaluates, claims once, runs."""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest
from mcp.shared.exceptions import MCPError

from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import ApproverPolicy, OnDeny
from hollow.gateway.denials import DISPOSITION_KEY, ENVELOPE_KEY
from hollow.store.memory import MemoryApprovalStore

from .conftest import skill
from .taskclient import TaskCreated, TasksClient, call, tasks_cancel, tasks_get

ECHO = skill("echoer", "mcp__fake__echo")
MARKER = "RAW-ARGS-MARKER-5521"


def setup(make_rig, *, scope="call", gate_ok=False):
    reg = GateRegistry()
    reg.gate(
        "sign_off",
        on_deny=OnDeny.ASK,
        message="needs sign-off",
        scope=scope,
        approvers=ApproverPolicy(roles=frozenset({"admin"})),
    )(lambda ctx: gate_ok)
    store = MemoryApprovalStore()
    eng = GateEngine(reg, store)
    rig = make_rig(
        visible=[ECHO],
        loaded=[ECHO],
        engine=eng,
        tool_gates={"echo": ("sign_off",)},
        approvals=store,
    )
    return rig, store


def echo_calls(rig) -> list:
    return [s for s in rig.downstream.seen if s["tool"] == "echo"]


async def only_approval(store):
    (a,) = await store.list_for_session("s1")
    return a


async def wait_done(c, task_id, tries=40):
    for _ in range(tries):
        t = await tasks_get(c, task_id)
        if t["status"] in ("completed", "failed", "cancelled"):
            return t
        await asyncio.sleep(0.02)
    raise AssertionError(f"task still {t['status']}")


async def test_task_capable_client_gets_a_durable_task(make_rig):
    rig, store = setup(make_rig)
    async with rig.client(extensions=[TasksClient()]) as c:
        t = await call(c, "echo", {"text": MARKER})
    assert isinstance(t, TaskCreated) and t.status == "working"
    wire = t.model_dump(by_alias=True)
    assert wire["resultType"] == "task" and "result" not in wire and "error" not in wire
    assert wire["statusMessage"].startswith("WAITING FOR APPROVAL")  # hollow's denial text
    assert "problem+json" not in wire["statusMessage"] and MARKER not in json.dumps(wire)
    env = wire["_meta"][ENVELOPE_KEY]
    assert env["remediation"] == "available" and env["remediationHints"] == [{"type": "task"}]
    # durable BEFORE it was returned, linked to the approval, with the FULL args (server-side)
    stored = await rig.gateway.tasks.store.get(t.task_id)
    a = await only_approval(store)
    assert stored.approval_ids == (a.id,) and stored.args == {"text": MARKER}
    assert a.args == {"text": MARKER} and MARKER not in repr(a)
    assert not echo_calls(rig)


async def test_client_without_tasks_gets_the_old_refusal(make_rig):
    rig, store = setup(make_rig)
    async with rig.client() as c:
        res = await c.call_tool("echo", {"text": "x"})
    assert res.is_error and "WAITING FOR APPROVAL" in res.content[0].text
    env = res.meta[ENVELOPE_KEY]
    assert env["remediation"] == "undisclosed" and "remediationHints" not in env
    assert await rig.gateway.tasks.store.list_open() == []
    # a 2025-11-25 client gets the refusal too, and no task
    async with rig.client(mode="legacy", extensions=[TasksClient()]) as c:
        res = await c.call_tool("echo", {"text": "y"})
    assert res.is_error and not isinstance(res, TaskCreated)
    assert await rig.gateway.tasks.store.list_open() == []


async def test_grant_runs_the_tool_and_completes_the_task_once(make_rig):
    rig, store = setup(make_rig)
    async with rig.client(extensions=[TasksClient()]) as c:
        t = await call(c, "echo", {"text": "hello"})
        working = await tasks_get(c, t.task_id)
        assert working["status"] == "working" and working["resultType"] == "complete"
        assert working["_meta"][ENVELOPE_KEY]["remediation"] == "available"
        a = await only_approval(store)
        await store.decide(a.id, granted=True, decided_by="mia", note="ok, mia here")
        done = await wait_done(c, t.task_id)
        assert done["status"] == "completed" and ENVELOPE_KEY not in done.get("_meta", {})
        res = done["result"]
        assert res["isError"] is False and res["_meta"][DISPOSITION_KEY] == "approved-executed"
        texts = [x["text"] for x in res["content"]]
        assert texts[0].startswith("Approved and executed")  # the server's statement comes first
        assert any("hello" in x for x in texts[1:])  # then the real tool result
        again = await wait_done(c, t.task_id)
        assert again["result"] == res
    assert len(echo_calls(rig)) == 1  # exactly once
    assert (await store.get(a.id)).consumed_at is not None  # the single-use grant was used up
    assert "mia" not in json.dumps(done)  # approver identity/comments never reach the client
    (rec,) = [r for r in await rig.audit.query(session_id="s1") if r.outcome == "allowed"]
    assert rec.tool == "echo" and rec.approval_ids == (a.id,)  # audited with the grant it used


async def test_claim_is_single_use_under_concurrent_drivers(make_rig):
    rig, store = setup(make_rig)
    async with rig.client(extensions=[TasksClient()]) as c:
        t = await call(c, "echo", {"text": "once"})
    a = await only_approval(store)
    await store.decide(a.id, granted=True, decided_by="mia")
    tasks = rig.gateway.tasks
    # five drivers (pollers / decision hooks, as if on different instances) race for one task
    saved = tasks._locks, tasks._bg
    results = []
    for _ in range(5):
        tasks._locks = {}  # no in-process serialization: only the store's claim guards
        tasks._bg = {}
        results.append(asyncio.create_task(tasks._advance(t.task_id)))
    await asyncio.gather(*results)
    del saved
    assert len(echo_calls(rig)) == 1
    done = await tasks.store.get(t.task_id)
    assert done.status == "completed" and done.disposition == "approved-executed"


async def test_mismatched_args_are_refused_at_consume(make_rig):
    rig, store = setup(make_rig)
    async with rig.client(extensions=[TasksClient()]) as c:
        t = await call(c, "echo", {"text": "approved text"})
        a = await only_approval(store)
        await store.decide(a.id, granted=True, decided_by="mia")
        # the stored binding no longer matches the call (digest still finds the grant)
        store._approvals[a.id] = dataclasses.replace(
            store._approvals[a.id], args={"text": "something else"}
        )
        done = await wait_done(c, t.task_id)
    assert done["status"] == "completed"
    assert done["result"]["isError"] is True
    assert done["result"]["_meta"][DISPOSITION_KEY] == "denied-not-executed"
    assert done["result"]["_meta"][ENVELOPE_KEY]["remediation"] == "undisclosed"
    assert not echo_calls(rig)  # the tool never ran
    assert (await store.get(a.id)).consumed_at is None  # and the grant was not burned


async def test_rejection_denies_without_running(make_rig):
    rig, store = setup(make_rig)
    async with rig.client(extensions=[TasksClient()]) as c:
        t = await call(c, "echo", {"text": "no"})
        a = await only_approval(store)
        await store.decide(a.id, granted=False, decided_by="mia", note="too risky, mia says")
        done = await wait_done(c, t.task_id)
    r = done["result"]
    assert done["status"] == "completed" and r["isError"] is True
    assert r["_meta"][DISPOSITION_KEY] == "denied-not-executed"
    assert r["_meta"][ENVELOPE_KEY] == {
        "reason": "insufficient_authorization",
        "remediation": "unavailable",
    }
    assert r["content"][0]["text"].startswith("The request was not approved")
    assert "mia" not in json.dumps(done) and "risky" not in json.dumps(done)
    assert not echo_calls(rig)


async def test_expired_approval_ends_the_task(make_rig):
    rig, store = setup(make_rig)
    async with rig.client(extensions=[TasksClient()]) as c:
        t = await call(c, "echo", {"text": "late"})
        a = await only_approval(store)
        store._approvals[a.id] = dataclasses.replace(store._approvals[a.id], decision_deadline=1.0)
        await store.expire_due(10.0)
        done = await wait_done(c, t.task_id)
    r = done["result"]
    assert r["_meta"][DISPOSITION_KEY] == "denied-not-executed"
    assert r["_meta"][ENVELOPE_KEY]["remediation"] == "undisclosed"
    assert not echo_calls(rig)


async def test_cancel_fences_the_task_against_a_late_grant(make_rig):
    rig, store = setup(make_rig)
    async with rig.client(extensions=[TasksClient()]) as c:
        t = await call(c, "echo", {"text": "never"})
        await tasks_cancel(c, t.task_id)
        a = await only_approval(store)
        await store.decide(a.id, granted=True, decided_by="mia")
        got = await tasks_get(c, t.task_id)
    assert got["status"] == "cancelled" and "result" not in got
    assert not echo_calls(rig)


async def test_tool_scope_grant_also_completes_the_task(make_rig):
    rig, store = setup(make_rig, scope="tool")  # hollow extension: a standing session grant
    async with rig.client(extensions=[TasksClient()]) as c:
        t = await call(c, "echo", {"text": "session"})
        a = await only_approval(store)
        await store.decide(a.id, granted=True, decided_by="mia")
        done = await wait_done(c, t.task_id)
        assert done["result"]["_meta"][DISPOSITION_KEY] == "approved-executed"
        # the same grant now covers further calls directly (not SEP-2848: documented deviation)
        res = await c.call_tool("echo", {"text": "again"})
    assert not res.is_error and len(echo_calls(rig)) == 2


async def test_task_ids_are_private_to_their_owner(make_rig):
    rig, store = setup(make_rig)
    async with rig.client(extensions=[TasksClient()]) as c:
        t = await call(c, "echo", {"text": "x"})
        with pytest.raises(MCPError) as unknown:
            await tasks_get(c, "no-such-task")
    other = rig.tokens.issue("s1", "r9", "mallory")  # right session, wrong subject
    async with rig.client(token=other, extensions=[TasksClient()]) as c2:
        with pytest.raises(MCPError) as foreign:
            await tasks_get(c2, t.task_id)
    assert unknown.value.error.code == foreign.value.error.code == -32602
    assert unknown.value.error.message == foreign.value.error.message


async def test_tasks_methods_need_the_capability(make_rig):
    rig, store = setup(make_rig)
    async with rig.client(extensions=[TasksClient()]) as c:
        t = await call(c, "echo", {"text": "x"})
    async with rig.client() as c2:  # same owner, but this client did not declare tasks
        with pytest.raises(MCPError) as e:
            await tasks_get(c2, t.task_id)
    assert e.value.error.code == -32021
    assert e.value.error.data["requiredCapabilities"]["extensions"] == {
        "io.modelcontextprotocol/tasks": {}
    }
