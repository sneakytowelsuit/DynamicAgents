"""TOOL-stage gating at the gateway: deny / pending / allow, consume timing, audit, events."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.config import ApprovalsConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import ApproverPolicy, OnDeny

from .conftest import skill
from .test_gateway import text_of

REPO = Path(__file__).resolve().parents[2]
MARKER = "RAW-ARGS-MARKER-5521"
ECHO = skill("echoer", "mcp__fake__echo", "mcp__fake__whoami", "mcp__fake__boom")


def engine(store, *, scope="call", tool_gates=None):
    reg = GateRegistry()
    reg.gate(
        "sign_off",
        on_deny=OnDeny.ASK,
        message="needs sign-off",
        approvers=ApproverPolicy(min_level="manager"),
        scope=scope,
    )(lambda c: False)
    reg.gate("never", message="never allowed")(lambda c: False)
    return GateEngine(
        reg,
        store,
        approvals_config=ApprovalsConfig(summary_review="optional"),
        tool_gates=tool_gates or {},
    )


def rig_with(make_rig, *, scope="call", gates=None, skill_obj=ECHO, **kw):
    store = InMemoryApprovalStore()
    gates = gates if gates is not None else {"echo": ("sign_off",)}
    rig = make_rig(
        visible=[skill_obj],
        loaded=[skill_obj],
        approvals=store,
        engine=engine(store, scope=scope),
        tool_gates=gates,
        **kw,
    )
    return rig, store


async def call(rig, tool="echo", **args):
    async with rig.client() as c:
        return await c.call_tool(tool, args or {"text": "hi"})


async def only_approval(store):
    (a,) = await store.list_for_session("s1")
    return a


async def test_ungated_tool_is_free_and_gated_one_is_pending(make_rig):
    rig, store = rig_with(make_rig)
    res = await call(rig, "whoami")
    assert not res.is_error and rig.downstream.seen[-1]["tool"] == "whoami"
    assert await store.list_for_session("s1") == []

    res = await call(rig, "echo", text=MARKER)
    txt = text_of(res)
    assert res.is_error and txt.startswith("WAITING FOR APPROVAL")
    assert "then stop" in txt and "problem+json:" in txt
    assert len(rig.downstream.seen) == 1  # echo never reached downstream
    a = await only_approval(store)
    assert a.tool == "mcp__fake__echo" and a.gate == "sign_off" and a.skill == "echoer"
    assert MARKER not in repr(a) and MARKER not in txt

    # events: a tool-stage gate event and an approval_requested carrying the owner-only args
    gate = next(d for t, d in rig.sessions.events if t == "gate" and d["stage"] == "tool")
    assert gate["verdict"] == "pending" and gate["problem"]["tool"] == "mcp__fake__echo"
    assert gate["problem"]["scope"] == "call" and MARKER not in json.dumps(gate)
    req = next(d for t, d in rig.sessions.events if t == "approval_requested")
    assert req["approval_id"] == a.id and req["tool"] == "mcp__fake__echo"
    assert req["scope"] == "call" and req["tool_args"] == {"text": MARKER}

    # audit: pending is recorded as "pending" with an approval-required problem, digest only
    recs = await rig.audit.query(session_id="s1")
    pend = next(r for r in recs if r.tool == "echo")
    assert pend.outcome == "pending" and pend.problem["type"].endswith("approval-required")
    assert pend.problem["approval_id"] == a.id and MARKER not in json.dumps(pend.problem)
    assert len(pend.args_digest) == 64


async def test_grant_allows_once_then_needs_a_new_approval(make_rig):
    rig, store = rig_with(make_rig)
    await call(rig, "echo", text="a")
    a = await only_approval(store)
    await store.decide(a.id, granted=True, decided_by="boss")

    res = await call(rig, "echo", text="a")  # same args: allowed
    assert not res.is_error and rig.downstream.seen[-1]["tool"] == "echo"
    assert (await store.get(a.id)).consumed_at is not None
    ok = [r for r in await rig.audit.query(session_id="s1") if r.outcome == "allowed"]
    assert ok and a.id in ok[0].approval_ids

    res = await call(rig, "echo", text="a")  # grant used: pending again, a NEW approval
    assert res.is_error and text_of(res).startswith("WAITING FOR APPROVAL")
    assert len(await store.list_for_session("s1")) == 2


async def test_different_args_do_not_reuse_a_grant(make_rig):
    rig, store = rig_with(make_rig)
    await call(rig, "echo", text="a")
    a = await only_approval(store)
    await store.decide(a.id, granted=True, decided_by="boss")
    res = await call(rig, "echo", text="b")
    assert res.is_error and not any(s["tool"] == "echo" for s in rig.downstream.seen)
    assert (await store.get(a.id)).consumed_at is None  # untouched, still good for text="a"


async def test_tool_scope_grant_covers_any_args_and_is_not_consumed(make_rig):
    rig, store = rig_with(make_rig, scope="tool")
    await call(rig, "echo", text="a")
    a = await only_approval(store)
    assert a.args_digest is None
    await store.decide(a.id, granted=True, decided_by="boss")
    for text in ("x", "y", "z"):
        assert not (await call(rig, "echo", text=text)).is_error
    assert (await store.get(a.id)).consumed_at is None


async def test_failed_credential_lookup_does_not_burn_the_grant(make_rig):
    rig, store = rig_with(make_rig, user_token=None)  # a user-mode tool with no user token
    await call(rig, "echo", text="a")
    a = await only_approval(store)
    await store.decide(a.id, granted=True, decided_by="boss")
    res = await call(rig, "echo", text="a")
    assert res.is_error and text_of(res).startswith("WAITING FOR THE USER")
    assert (await store.get(a.id)).consumed_at is None  # consumed only right before the call


async def test_downstream_failure_after_consume_spends_the_grant(make_rig):
    rig, store = rig_with(make_rig, gates={"boom": ("sign_off",)})
    await call(rig, "boom")
    a = await only_approval(store)
    await store.decide(a.id, granted=True, decided_by="boss")
    res = await call(rig, "boom")
    assert res.is_error and "kaboom" in text_of(res)
    assert (await store.get(a.id)).consumed_at is not None  # at-most-once, documented


async def test_concurrent_duplicate_calls_run_once(make_rig):
    import asyncio

    rig, store = rig_with(make_rig)
    await call(rig, "echo", text="a")
    a = await only_approval(store)
    await store.decide(a.id, granted=True, decided_by="boss")
    r1, r2 = await asyncio.gather(call(rig, "echo", text="a"), call(rig, "echo", text="a"))
    outcomes = sorted(r.is_error for r in (r1, r2))
    seen = [s for s in rig.downstream.seen if s["tool"] == "echo"]
    assert len(seen) == 1 and outcomes == [False, True]


async def test_denying_gate_blocks_with_problem(make_rig):
    rig, _ = rig_with(make_rig, gates={"echo": ("never",)})
    res = await call(rig, "echo", text="a")
    txt = text_of(res)
    assert res.is_error and txt.startswith("BLOCKED (cannot be approved)")
    assert "do not suggest asking anyone to approve it" in txt
    assert not any(s["tool"] == "echo" for s in rig.downstream.seen)
    rec = next(r for r in await rig.audit.query(session_id="s1") if r.tool == "echo")
    assert rec.outcome == "denied" and rec.problem["stage"] == "tool"


async def test_skill_adds_gates_to_operator_gates(make_rig):
    sk = replace(ECHO, tool_requires={"mcp__fake__whoami": ("never",), "mcp__fake__echo": ()})
    rig, store = rig_with(make_rig, skill_obj=sk)
    assert (await call(rig, "whoami")).is_error  # skill-declared gate
    res = await call(rig, "echo", text="a")  # operator gate still applies
    assert text_of(res).startswith("WAITING FOR APPROVAL")


async def test_unloaded_skill_mapping_means_operator_gates_only(make_rig):
    other = replace(
        skill("other", "mcp__fake__whoami"), tool_requires={"mcp__fake__whoami": ("never",)}
    )
    store = InMemoryApprovalStore()
    rig = make_rig(
        visible=[ECHO, other],
        loaded=[ECHO],
        approvals=store,
        engine=engine(store),
        tool_gates={"echo": ("sign_off",)},
    )
    # `other` is not loaded, and ECHO's allowed-tools also cover whoami: its gates are not applied
    assert not (await call(rig, "whoami")).is_error


async def test_skill_script_tool_is_gated(make_rig):
    rn = skill("release-notes", "mcp__skills__release_notes__format_notes")
    store = InMemoryApprovalStore()
    reg = engine(store)
    reg.configure_tools({"mcp__skills__*": ("sign_off",)}, [])
    rig = make_rig(visible=[rn], loaded=[rn], approvals=store, engine=reg)
    shutil.copytree(REPO / "skills/release-notes", rig.sessions.handle.skills_dir / "release-notes")
    args = {"version": "1.2.0", "changes": ["feat: add X"]}
    async with rig.client("/mcp/skills") as c:
        res = await c.call_tool("release_notes__format_notes", args)
        assert res.is_error and text_of(res).startswith("WAITING FOR APPROVAL")
        a = await only_approval(store)
        assert a.tool == "mcp__skills__release_notes__format_notes"
        await store.decide(a.id, granted=True, decided_by="boss")
        res = await c.call_tool("release_notes__format_notes", args)
        assert not res.is_error and text_of(res).startswith("## 1.2.0")
    assert (await store.get(a.id)).consumed_at is not None
