"""PreToolUse enforcement of TOOL-stage gates for harness built-ins (real engine, no SDK)."""

from __future__ import annotations

from dataclasses import replace

from hollow.adapters.claude_sdk.adapter import default_ledger as SessionLedger
from hollow.adapters.claude_sdk.hooks import HookLogic
from hollow.adapters.claude_sdk.session import SessionState
from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.config import ApprovalsConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import ApproverPolicy, OnDeny, Plan, Principal, RequestContext, SkillManifest

MARKER = "SECRET-CMD-MARKER-31337"


def pre(name, **inp):
    return {"tool_name": name, "tool_input": inp}


def decided(out):
    h = out["hookSpecificOutput"]
    return h["permissionDecision"], h.get("permissionDecisionReason", "")


def make(tmp_path, *, skills=(), tool_gates=None, scope="call"):
    reg = GateRegistry()
    reg.gate(
        "shell_ok", on_deny=OnDeny.ASK, message="shell needs sign-off", scope=scope,
        approvers=ApproverPolicy(min_level="manager"),
    )(lambda c: False)  # fmt: skip
    reg.gate("nope", message="never")(lambda c: False)
    reg.gate("halting", on_deny=OnDeny.HALT, message="stop everything")(lambda c: False)
    store = InMemoryApprovalStore()
    eng = GateEngine(
        reg,
        store,
        approvals_config=ApprovalsConfig(summary_review="optional"),
        tool_gates=tool_gates if tool_gates is not None else {"Bash": ("shell_ok",)},
    )
    ctx = RequestContext("sess", "req", Principal("u"), "hi", approvals=store)
    plan = Plan(ctx, False, (), tuple(skills), {}, None, (), ())
    ws = tmp_path / "ws"
    sd = ws / ".claude" / "skills"
    sd.mkdir(parents=True)
    st = SessionState("sess", ws, sd, SessionLedger(["Skill", "Read", "Bash", "Grep"]))
    st.update_plan(plan)
    return st, HookLogic(st, eng, ledger_factory=SessionLedger), store


def events(st):
    out = []
    while not st.queue.empty():
        kind, ev = st.queue.get_nowait()
        out.append(ev)
    return out


async def test_ungated_builtin_is_allowed_and_gated_one_is_pending(tmp_path):
    st, h, store = make(tmp_path)
    assert decided(await h.pre_tool_use(pre("Grep", pattern="x")))[0] == "allow"

    d, reason = decided(await h.pre_tool_use(pre("Bash", command=f"rm -rf /tmp/{MARKER}")))
    assert d == "deny" and reason.startswith("WAITING FOR APPROVAL") and "then stop" in reason
    assert MARKER not in reason
    (a,) = await store.list_for_session("sess")
    assert a.tool == "Bash" and a.gate == "shell_ok" and a.args_digest and MARKER not in repr(a)
    evs = events(st)
    gate = next(e for e in evs if e.type == "gate")
    assert gate.data["stage"] == "tool" and gate.data["problem"]["scope"] == "call"
    req = next(e for e in evs if e.type == "approval_requested")
    assert req.data["tool"] == "Bash" and req.data["tool_args"] == {
        "command": f"rm -rf /tmp/{MARKER}"
    }


async def test_grant_is_consumed_by_the_hook(tmp_path):
    st, h, store = make(tmp_path)
    await h.pre_tool_use(pre("Bash", command="ls"))
    (a,) = await store.list_for_session("sess")
    await store.decide(a.id, granted=True, decided_by="boss")
    assert decided(await h.pre_tool_use(pre("Bash", command="ls")))[0] == "allow"
    assert (await store.get(a.id)).consumed_at is not None
    # used up; same call asks again, and other arguments never matched
    assert decided(await h.pre_tool_use(pre("Bash", command="ls")))[1].startswith("WAITING")
    assert decided(await h.pre_tool_use(pre("Bash", command="pwd")))[1].startswith("WAITING")


async def test_tool_scope_grant_covers_other_args(tmp_path):
    st, h, store = make(tmp_path, scope="tool")
    await h.pre_tool_use(pre("Bash", command="ls"))
    (a,) = await store.list_for_session("sess")
    await store.decide(a.id, granted=True, decided_by="boss")
    for cmd in ("ls", "pwd", "id"):
        assert decided(await h.pre_tool_use(pre("Bash", command=cmd)))[0] == "allow"


async def test_skill_declared_gate_on_a_builtin(tmp_path):
    sk = SkillManifest(
        "s", "d", "t", allowed_tools=("Bash(echo:*)",), tool_requires={"Bash": ("nope",)}
    )
    st, h, _ = make(tmp_path, skills=[sk], tool_gates={})
    st.ledger.unlock(sk)
    st.loaded.add("s")
    d, reason = decided(await h.pre_tool_use(pre("Bash", command="echo hi")))
    assert d == "deny" and reason.startswith("BLOCKED") and "stage" in reason
    assert decided(await h.pre_tool_use(pre("Grep", pattern="x")))[0] == "allow"


async def test_halt_mode_interrupts_the_turn(tmp_path):
    st, h, _ = make(tmp_path, tool_gates={"Bash": ("halting",)})
    called = []

    async def interrupt():
        called.append(1)

    st.interrupt = interrupt
    d, _ = decided(await h.pre_tool_use(pre("Bash", command="ls")))
    assert d == "deny" and st.halt_reasons
    assert any(e.type == "halted" for e in events(st))


async def test_mcp_tools_are_not_judged_by_the_hook(tmp_path):
    # the gateway enforces those; judging them here too would consume a grant twice
    st, h, store = make(tmp_path, tool_gates={"mcp__*": ("nope",)})
    st.ledger = SessionLedger(["mcp__tix__x"])
    assert decided(await h.pre_tool_use(pre("mcp__tix__x")))[0] == "allow"
    assert await store.list_for_session("sess") == []


async def test_ledger_denial_comes_before_tool_gates(tmp_path):
    st, h, store = make(tmp_path, tool_gates={"Write": ("shell_ok",)})
    d, reason = decided(await h.pre_tool_use(pre("Write", file_path="x")))
    assert d == "deny" and "not permitted" in reason
    assert await store.list_for_session("sess") == []


def test_manifest_replace_keeps_tool_requires():
    sk = SkillManifest("s", "d", "t", tool_requires={"Bash": ("g",)})
    assert replace(sk, digest="x").tool_requires == {"Bash": ("g",)}


async def test_pending_builtin_is_deferred_when_enabled(tmp_path):
    st, h, store = make(tmp_path)
    h.defer_pending = True
    out = await h.pre_tool_use(pre("Bash", command="rm -rf /tmp/x"))
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "defer"  # never an allow
    assert spec["permissionDecisionReason"].startswith("WAITING FOR APPROVAL")
    assert st.deferred == "Bash"
    (a,) = await store.list_for_session("sess")
    assert a.tool == "Bash"  # the approval was requested exactly as for a denial
    assert any(e.type == "approval_requested" for e in events(st))
    # a blocked (not pending) call is still a deny, with or without defer
    st2, h2, _ = make(tmp_path / "b", tool_gates={"Bash": ("never",)})
    h2.defer_pending = True
    assert decided(await h2.pre_tool_use(pre("Bash", command="ls")))[0] == "deny"
    assert st2.deferred is None


async def test_deferred_call_runs_again_after_the_grant(tmp_path):
    st, h, store = make(tmp_path)
    h.defer_pending = True
    cmd = {"command": "echo hi"}
    assert (await h.pre_tool_use(pre("Bash", **cmd)))["hookSpecificOutput"][
        "permissionDecision"
    ] == "defer"
    (a,) = await store.list_for_session("sess")
    await store.decide(a.id, granted=True, decided_by="mia")
    # the resume turn re-fires the hook for the deferred call: now allowed (and the grant used)
    assert decided(await h.pre_tool_use(pre("Bash", **cmd)))[0] == "allow"
    assert (await store.get(a.id)).consumed_at is not None
