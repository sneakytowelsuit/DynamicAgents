"""Per-tool gating (docs/wave4.md section 3): parsing, union, keys, consume, standing, privacy."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace

import pytest

from hollow.core import problems as P
from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.config import ApprovalsConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.skills import parse_skill_md
from hollow.core.toolgate import args_digest
from hollow.core.types import (
    ApprovalState,
    ApproverPolicy,
    McpServerSpec,
    OnDeny,
    Principal,
    RequestContext,
    SkillManifest,
    StandingApproval,
    ToolCall,
    Verdict,
)
from hollow.store.memory import MemoryStandingApprovalStore

# ---------------------------------------------------------------- parsing


def md(req: str) -> str:
    return f'---\nname: s\ndescription: d\nmetadata:\n  hollow-tool-requires: "{req}"\n---\nbody\n'


def test_parse_tool_requires():
    r = parse_skill_md(md("mcp__t__a=g1,g2 Bash=shell mcp__t__a=g3,g1"), dir_name="s")
    assert r.ok, r.problems
    assert r.manifest.tool_requires == {"mcp__t__a": ("g1", "g2", "g3"), "Bash": ("shell",)}


@pytest.mark.parametrize("bad", ["justatool", "tool=", "=gate", "a=b c"])
def test_parse_tool_requires_malformed(bad):
    r = parse_skill_md(md(bad), dir_name="s")
    assert any("hollow-tool-requires" in p for p in r.problems)


def test_no_tool_requires_is_empty():
    r = parse_skill_md("---\nname: s\ndescription: d\n---\nx\n", dir_name="s")
    assert r.manifest.tool_requires == {}


# ---------------------------------------------------------------- engine rig

SERVER = McpServerSpec(
    "tix",
    "http://x",
    tool_gates={"close_*": ("op_gate",), "plain": ()},
)


def make(*, scope="call", standing=False, **kw):
    reg = GateRegistry()
    calls: list[ToolCall] = []

    def pred(ctx):
        calls.append(ctx.tool)
        return False

    reg.gate(
        "op_gate",
        on_deny=OnDeny.ASK,
        message="needs sign-off",
        approvers=ApproverPolicy(min_level="manager"),
        scope=scope,
    )(pred)
    reg.gate("skill_gate", on_deny=OnDeny.ASK, message="skill says ask", scope=scope)(pred)
    reg.gate("always", on_deny=OnDeny.DENY, message="never")(lambda c: False)
    store = InMemoryApprovalStore()
    st = MemoryStandingApprovalStore() if standing else None
    eng = GateEngine(
        reg,
        store,
        default_approvers=ApproverPolicy(min_level="admin"),
        standing=st,
        approvals_config=ApprovalsConfig(summary_review="optional"),
        approval_ttl_s=1000,
        tool_gates={"Bash": ("op_gate",), "mcp__skills__*": ("always",)},
        servers=[SERVER],
        **kw,
    )
    return eng, store, st, calls


def ctx(session="s1"):
    return RequestContext(session, "r1", Principal("alice"), "do it")


def tc(tool="close_stale", args=None, server="tix"):
    args = args if args is not None else {"days": 30}
    name = f"mcp__{server}__{tool}" if server else tool
    return ToolCall(name, args, args_digest(args), server, tool if server else None)


SK = SkillManifest("admin", "d", "t", digest="d1")


# ---------------------------------------------------------------- union + globs


def test_gate_names_union_and_globs():
    eng, *_ = make()
    sk = replace(
        SK,
        tool_requires={
            "mcp__tix__close_stale": ("skill_gate", "op_gate"),
            "mcp__tix__*": ("always",),
        },
    )
    got = eng.gates_for_tool(tc("close_stale"), sk)
    assert got == ("op_gate", "skill_gate", "always")  # operator first, deduplicated
    # the skill cannot remove the operator's gate, and unrelated tools stay free
    assert eng.gates_for_tool(tc("close_stale"), SK) == ("op_gate",)
    assert eng.gates_for_tool(tc("whoami"), SK) == ()
    assert eng.gates_for_tool(tc("plain"), SK) == ()
    # glob over the BARE name: `close_*` matches close_x, not a tool merely containing it
    assert eng.gates_for_tool(tc("close_x"), None) == ("op_gate",)
    assert eng.gates_for_tool(tc("reclose_x"), None) == ()
    # built-ins and skill-script tools use the engine-level globs over the full name
    assert eng.gates_for_tool(tc("Bash", server=None), None) == ("op_gate",)
    assert eng.gates_for_tool(tc("Read", server=None), None) == ()
    assert eng.gates_for_tool(tc("x", server="skills"), None) == ("always",)


async def test_no_gates_is_free():
    eng, *_ = make()
    d = await eng.evaluate_tool(ctx(), SK, tc("whoami"))
    assert d.allowed and d.consume == () and d.outcomes == ()


async def test_skill_can_add_a_gate_that_denies():
    eng, *_ = make()
    sk = replace(SK, tool_requires={"mcp__tix__whoami": ("always",)})
    d = await eng.evaluate_tool(ctx(), sk, tc("whoami"))
    assert d.verdict is Verdict.DENY
    prob = d.problem()
    assert prob.extensions["stage"] == "tool" and prob.extensions["tool"] == "mcp__tix__whoami"


async def test_unknown_gate_fails_closed():
    eng, *_ = make()
    sk = replace(SK, tool_requires={"mcp__tix__whoami": ("no_such_gate",)})
    d = await eng.evaluate_tool(ctx(), sk, tc("whoami"))
    assert d.verdict is Verdict.DENY
    assert d.problem().extensions["category"] == "error"


# ---------------------------------------------------------------- approval keys and scope


async def pending(eng, call, skill=SK, c=None):
    d = await eng.evaluate_tool(c or ctx(), skill, call)
    assert d.verdict is Verdict.PENDING, d
    return d.outcomes[0].result.approval_id, d


async def grant(store, aid, **kw):
    return await store.decide(aid, granted=True, decided_by="boss", **kw)


async def test_call_scope_key_and_problem_extensions():
    eng, store, *_ = make()
    aid, d = await pending(eng, tc())
    a = await store.get(aid)
    assert (a.tool, a.args_digest, a.gate, a.skill) == (
        "mcp__tix__close_stale",
        args_digest({"days": 30}),
        "op_gate",
        "admin",
    )
    ext = d.problem().extensions
    assert ext["tool"] == "mcp__tix__close_stale" and ext["scope"] == "call"
    assert ext["stage"] == "tool" and ext["approvable"] is True
    # idempotent while requested
    aid2, _ = await pending(eng, tc())
    assert aid2 == aid


async def test_tool_scope_key_has_no_args():
    eng, store, *_ = make(scope="tool")
    aid, d = await pending(eng, tc())
    a = await store.get(aid)
    assert a.tool == "mcp__tix__close_stale" and a.args_digest is None
    assert d.problem().extensions["scope"] == "tool"
    await grant(store, aid)
    # any args are allowed, repeatedly (a tool-scope grant is never consumed)
    for days in (1, 2, 3):
        d = await eng.evaluate_tool(ctx(), SK, tc(args={"days": days}))
        assert d.allowed and d.consume == ()
    assert (await store.get(aid)).consumed_at is None
    # another tool needs its own approval
    d = await eng.evaluate_tool(ctx(), SK, tc("close_other"))
    assert d.verdict is Verdict.PENDING


async def test_call_scope_grant_is_single_use():
    eng, store, *_ = make()
    aid, _ = await pending(eng, tc())
    await grant(store, aid)
    d = await eng.evaluate_tool(ctx(), SK, tc())
    assert d.allowed and d.consume == (aid,)
    assert (await store.get(aid)).consumed_at is None  # evaluation does not burn it
    assert await eng.consume(d, ctx()) is None
    assert (await store.get(aid)).consumed_at is not None
    # a consumed grant counts as absent: the same call needs a NEW approval
    d2 = await eng.evaluate_tool(ctx(), SK, tc())
    assert d2.verdict is Verdict.PENDING
    assert d2.outcomes[0].result.approval_id != aid
    assert "already used" in d2.outcomes[0].result.reason


async def test_different_args_need_a_new_approval():
    eng, store, *_ = make()
    aid, _ = await pending(eng, tc(args={"days": 30}))
    await grant(store, aid)
    d = await eng.evaluate_tool(ctx(), SK, tc(args={"days": 1}))
    assert d.verdict is Verdict.PENDING and d.outcomes[0].result.approval_id != aid
    # and the original grant is still good for the original args
    assert (await eng.evaluate_tool(ctx(), SK, tc(args={"days": 30}))).allowed


async def test_concurrent_duplicate_consume_fails_closed():
    eng, store, *_ = make()
    aid, _ = await pending(eng, tc())
    await grant(store, aid)
    d1, d2 = await asyncio.gather(
        eng.evaluate_tool(ctx(), SK, tc()), eng.evaluate_tool(ctx(), SK, tc())
    )
    assert d1.allowed and d2.allowed  # both saw a valid grant ...
    r1, r2 = await asyncio.gather(eng.consume(d1, ctx()), eng.consume(d2, ctx()))
    assert sorted(r is None for r in (r1, r2)) == [False, True]  # ... exactly one may use it
    loser = r1 or r2
    assert loser.verdict is Verdict.DENY
    assert "already used" in loser.reasons[0]
    assert loser.problem().extensions["stage"] == "tool"


async def test_consume_without_store_fails_closed():
    eng, store, *_ = make()
    aid, _ = await pending(eng, tc())
    await grant(store, aid)
    d = await eng.evaluate_tool(ctx(), SK, tc())
    eng.approvals = None
    out = await eng.consume(d, ctx())
    assert out is not None and out.verdict is Verdict.DENY


async def test_rejected_then_rerequest_chain_is_per_key():
    eng, store, *_ = make()
    aid, _ = await pending(eng, tc())
    await store.decide(aid, granted=False, decided_by="boss", note="no")
    d = await eng.evaluate_tool(ctx(), SK, tc())
    assert d.verdict is Verdict.DENY and d.problem().extensions["rejected"] is True
    # a different call is unaffected by that rejection
    d = await eng.evaluate_tool(ctx(), SK, tc(args={"days": 1}))
    assert d.verdict is Verdict.PENDING


async def test_scheduled_grant_is_pending_until_effective():
    eng, store, *_ = make()
    aid, _ = await pending(eng, tc())
    await grant(store, aid, effective_at=time.time() + 3600)
    d = await eng.evaluate_tool(ctx(), SK, tc())
    assert d.verdict is Verdict.PENDING
    assert d.problem().extensions["effective_at"] > time.time()


async def test_stale_skill_digest_needs_new_approval():
    eng, store, *_ = make()
    aid, _ = await pending(eng, tc())
    await grant(store, aid)
    changed = replace(SK, digest="d2")
    d = await eng.evaluate_tool(ctx(), changed, tc())
    assert d.verdict is Verdict.PENDING and "skill changed" in d.outcomes[0].result.reason


async def test_standing_approval_applies_at_tool_stage():
    eng, store, standing, _ = make(standing=True)
    now = time.time()
    await standing.create(
        StandingApproval(
            id="st1",
            requester="alice",
            gate="op_gate",
            skill=None,
            starts_at=now - 10,
            ends_at=now + 1000,
            created_by="boss",
        )
    )
    d = await eng.evaluate_tool(ctx(), SK, tc())
    assert d.allowed and len(d.consume) == 1  # auto-granted, still single-use
    a = await store.get(d.consume[0])
    assert a.state is ApprovalState.GRANTED and a.via_standing == "st1" and a.tool
    assert await eng.consume(d, ctx()) is None
    # next identical call: a fresh auto-grant (standing keeps applying)
    d2 = await eng.evaluate_tool(ctx(), SK, tc())
    assert d2.allowed and d2.consume != d.consume


async def test_approval_holds_no_raw_args():
    marker = "RAW-ARG-MARKER-991"
    eng, store, *_ = make()
    aid, d = await pending(eng, tc(args={"note": marker}))
    a = await store.get(aid)
    assert marker not in repr(a)
    assert marker not in repr(d.problem())


def test_problem_reserved_members():
    assert {"tool", "scope"} <= P.RESERVED


async def test_call_grant_stores_full_args_and_consume_compares_them():
    eng, store, *_ = make()
    call = tc(args={"days": 30, "dry_run": False})
    aid, _ = await pending(eng, call)
    assert (await store.get(aid)).args == {"days": 30, "dry_run": False}
    await grant(store, aid)
    d = await eng.evaluate_tool(ctx(), SK, call)
    assert d.allowed
    # same digest INDEX, different arguments (a forged/colliding call): refused, grant unused
    other = ToolCall(call.name, {"days": 31}, call.args_digest, call.server, call.tool)
    denied = await eng.consume(d, ctx(), other)
    assert denied is not None and denied.verdict is Verdict.DENY
    assert (await store.get(aid)).consumed_at is None
    # the same value spelled differently is the same call
    same = ToolCall(
        call.name, {"dry_run": False, "days": 30.0}, call.args_digest, "tix", "close_stale"
    )
    assert await eng.consume(d, ctx(), same) is None
