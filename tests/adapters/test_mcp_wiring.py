"""Claude adapter: MCP server registration from visible skills, capability token, session handle."""

from __future__ import annotations

from pathlib import Path

from hollow.adapters.claude_sdk.adapter import ClaudeSDKAdapter, tool_names
from hollow.adapters.claude_sdk.session import SessionState
from hollow.core.ledger import SessionLedger
from hollow.core.types import Plan, Principal, RequestContext, SkillManifest
from hollow.gateway import CapabilityTokens

GW = {"base_url": "http://127.0.0.1:8080", "token": "CAP", "servers": ["tickets", "billing"]}


def skill(name, allowed=(), mcp=None):
    md = {"hollow-mcp": mcp} if mcp else {}
    return SkillManifest(name, "d", "t", allowed_tools=tuple(allowed), metadata=md)


def plan(skills, gateway=GW):
    extra = {"gateway": gateway} if gateway else {}
    ctx = RequestContext("s1", "r1", Principal("bob"), "hi", extra=extra)
    return Plan(ctx, False, (), tuple(skills), {}, None, ())


def adapter(**kw):
    return ClaudeSDKAdapter(engine=None, base_prompt="p\nq", **kw)  # type: ignore[arg-type]


def test_registers_servers_of_visible_skills_plus_skills():
    p = plan([skill("a", ["mcp__tickets__whoami"], mcp="tickets"), skill("b", mcp="nope")])
    assert adapter().mcp_server_names(p) == ["tickets", "skills"]  # `nope` is not configured
    cfg = adapter().mcp_config(p)
    assert cfg["tickets"] == {
        "type": "http",
        "url": "http://127.0.0.1:8080/mcp/tickets",
        "headers": {"Authorization": "Bearer CAP"},
    }
    assert cfg["skills"]["url"].endswith("/mcp/skills")
    assert "billing" not in cfg  # no visible skill references it


def test_hidden_skills_do_not_register_their_servers():
    assert adapter().mcp_server_names(plan([skill("a")])) == ["skills"]


def test_no_gateway_no_mcp():
    p = plan([skill("a", mcp="tickets")], gateway=None)
    assert adapter().mcp_config(p) == {}


def test_options_pass_mcp_servers_and_keep_strict_config(tmp_path):
    a = adapter()
    p = plan([skill("a", ["Bash(ls)", "mcp__tickets__whoami"], mcp="tickets")])
    st = SessionState("s1", tmp_path / "ws", tmp_path / "ws" / "sk", SessionLedger(["Read"]))
    st.update_plan(p)
    opts = a.build_options(st, p, a._hooks(st))
    assert set(opts.mcp_servers) == {"tickets", "skills"}
    assert opts.strict_mcp_config is True
    assert opts.tools == ["Skill", "Read", "Glob", "Grep", "Bash"]  # mcp__ names are not built-ins
    assert opts.allowed_tools == ["mcp__tickets", "mcp__skills"]


def test_tool_names_skip_mcp():
    assert tool_names(["mcp__x__y", "Read", "Bash(ls:*)"]) == ["Read", "Bash"]


def test_live_turn_only_while_a_turn_runs(tmp_path: Path):
    a = adapter()
    p = plan([skill("a")])
    assert a.live_turn("s1") is None  # cold
    st = a._state(p, tmp_path / "ws")
    st.update_plan(p)
    assert a.live_turn("s1") is None  # warm but no running turn
    st.lock._locked = True  # simulate the turn holding the lock
    h = a.live_turn("s1")
    assert h is not None and h.request is p.request and h.workspace == st.workspace


def test_client_reconnects_only_when_token_nears_expiry(tmp_path):
    a = adapter()
    toks = CapabilityTokens("s")
    st = SessionState("s1", tmp_path, tmp_path, SessionLedger())
    p = plan([skill("a")])
    st.gateway_token = toks.issue("s1", "r0", "u", ttl_s=3600)
    assert a._token_stale(st, p) is False
    st.gateway_token = toks.issue("s1", "r0", "u", ttl_s=100)
    assert a._token_stale(st, p) is True
    st.gateway_token = None
    assert a._token_stale(st, p) is False


async def test_permission_fallthrough_is_a_deny_and_defer_is_on_by_default(tmp_path):
    """A `defer` the CLI ignores falls through to the permission flow; that flow must deny."""
    a = adapter()
    p = plan([skill("a", ["Bash(ls)"])])
    st = SessionState("s1", tmp_path / "ws", tmp_path / "ws" / "sk", SessionLedger(["Read"]))
    st.update_plan(p)
    opts = a.build_options(st, p, a._hooks(st))
    assert opts.can_use_tool is not None
    res = await opts.can_use_tool("Bash", {"command": "rm -rf /"}, None)
    assert res.behavior == "deny" and "not approved by a gate" in res.message
    assert a.defer_pending is True and a._hooks(st).defer_pending is True
    assert ClaudeSDKAdapter_from_config_defer(False) is False


def ClaudeSDKAdapter_from_config_defer(value: bool) -> bool:  # noqa: N802
    from hollow.adapters.claude_sdk.adapter import ClaudeSDKAdapter
    from hollow.core.config import HollowConfig

    cfg = HollowConfig(harness={"defer_pending": value})
    return ClaudeSDKAdapter.from_config(cfg, adapter().engine).defer_pending
