"""PreToolUse / PostToolUse write the event history for harness built-ins
(docs/policy-dogwood.md); MCP tools are the gateway's to record."""

from __future__ import annotations

from hollow.adapters.claude_sdk.adapter import default_ledger as SessionLedger
from hollow.adapters.claude_sdk.hooks import HookLogic
from hollow.adapters.claude_sdk.session import SessionState
from hollow.core.config import HistoryConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import OnDeny, Plan, Principal, RequestContext
from hollow.policy.history import HistoryRecorder
from hollow.store.history import MemoryHistoryStore

CFG = HistoryConfig.model_validate(
    {
        "record_fields": {"Read": ["file_path"], "Bash": ["command"]},
        "tags": {"secret": {"tool": "Read", "field": "file_path", "glob": ["**/.env"]}},
    }
)


def make(tmp_path, *, tool_gates=None, with_history=True):
    reg = GateRegistry()
    reg.gate("nope", on_deny=OnDeny.DENY, message="never")(lambda c: False)
    eng = GateEngine(reg, tool_gates=tool_gates or {})
    store = MemoryHistoryStore()
    rec = HistoryRecorder(store, CFG, harness="claude_sdk") if with_history else None
    ctx = RequestContext("sess", "req", Principal("u"), "hi")
    ws = tmp_path / "ws"
    sd = ws / ".claude" / "skills"
    sd.mkdir(parents=True)
    st = SessionState("sess", ws, sd, SessionLedger(["Skill", "Read", "Bash", "Grep"]))
    st.update_plan(Plan(ctx, False, (), (), {}, None, (), ()))
    return HookLogic(st, eng, ledger_factory=SessionLedger, history=rec), store


def pre(name, **inp):
    return {"tool_name": name, "tool_input": inp}


def decision(out):
    return out["hookSpecificOutput"]["permissionDecision"]


async def test_a_builtin_call_is_a_request_then_a_response(tmp_path):
    h, store = make(tmp_path)
    assert decision(await h.pre_tool_use(pre("Read", file_path="ws/app/.env"))) == "allow"
    assert await h.post_tool_use(pre("Read", file_path="ws/app/.env")) == {}
    req, resp = await store.query()
    assert (req.action, req.kind, req.status, req.gate) == ("Read", "request", "allowed", None)
    assert (resp.kind, resp.status) == ("response", "ok")
    assert resp.principal == "u" and resp.session_id == "sess" and resp.harness == "claude_sdk"
    assert resp.fields == {"file_path": "ws/app/.env"} and resp.tags == ("secret",)


async def test_a_failed_builtin_is_an_error_event(tmp_path):
    h, store = make(tmp_path)
    await h.pre_tool_use(pre("Bash", command="ls"))
    await h.post_tool_failure({"tool_name": "Bash", "tool_input": {"command": "ls"}, "error": "x"})
    assert [(e.kind, e.status) for e in await store.query()] == [
        ("request", "allowed"),
        ("error", "error"),
    ]  # noqa: E501


async def test_denied_calls_and_mcp_tools_are_not_recorded_here(tmp_path):
    h, store = make(tmp_path, tool_gates={"Bash": ("nope",)})
    assert decision(await h.pre_tool_use(pre("Bash", command="ls"))) == "deny"
    await h.post_tool_use(pre("mcp__fake__echo", text="x"))  # the gateway records MCP calls
    await h.post_tool_use(pre("Skill", skill="x"))  # skill loads are recorded when they load
    assert await store.query() == []


async def test_history_off_changes_nothing(tmp_path):
    h, store = make(tmp_path, with_history=False)
    assert decision(await h.pre_tool_use(pre("Read", file_path="a"))) == "allow"
    assert await h.post_tool_use(pre("Read", file_path="a")) == {}
    assert await store.query() == []


def test_post_hooks_are_registered_only_when_history_is_bound(tmp_path):
    from hollow.adapters.claude_sdk import ClaudeSDKAdapter

    h, _ = make(tmp_path)
    ad = ClaudeSDKAdapter(h.engine, model="m", cli_path="/x/claude")  # type: ignore[arg-type]
    assert set(ad.build_options(h.state, h.state.plan, h).hooks) == {
        "PreToolUse",
        "UserPromptSubmit",
    }
    ad.bind_history(HistoryRecorder(MemoryHistoryStore(), CFG, harness="claude_sdk"))
    hooks = ad.build_options(h.state, h.state.plan, h).hooks
    assert {"PostToolUse", "PostToolUseFailure"} <= set(hooks)
