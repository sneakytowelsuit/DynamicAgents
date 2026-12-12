import asyncio
from pathlib import Path

import pytest

from hollow.adapters.claude_sdk.profile import CLAUDE_PROFILE
from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.config import HollowConfig, default_config, load_config
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.runtime import HollowRuntime
from hollow.core.types import (
    HollowEvent,
    Policy,
    Principal,
    RequestContext,
    RouteResult,
    SkillPrediction,
)
from hollow.sources import LocalSkillSource


def test_config(tmp_path):
    assert load_config(tmp_path / "missing.yaml") == default_config()
    assert default_config().skills[0].path == "skills"
    p = tmp_path / "h.yaml"
    p.write_text("preconditions: [a]\nrouter: {kind: x}\ngate_timeout_s: 2\n")
    c = load_config(p)
    assert c.preconditions == ["a"] and c.router == {"kind": "x"} and c.gate_timeout_s == 2
    p.write_text("bogus: 1\n")
    with pytest.raises(ValueError):
        load_config(p)


def mk(root: Path, name: str, requires="", on_deny=""):
    d = root / name
    d.mkdir(parents=True)
    meta = ""
    if requires:
        meta += f'  hollow-requires: "{requires}"\n'
    if on_deny:
        meta += f'  hollow-on-deny: "{on_deny}"\n'
    md = f"---\nname: {name}\ndescription: d\nmetadata:\n{meta or '  x: y'}\n---\n"
    (d / "SKILL.md").write_text(md)


class FakeRouter:
    name = "fake"

    def __init__(self, *names):
        self.names = names

    async def route(self, prompt, skills, ctx):
        return RouteResult(tuple(SkillPrediction(n, 0.9, "fake") for n in self.names), "fake")


class FakeAdapter:
    name = "fake"
    profile = CLAUDE_PROFILE

    def __init__(self, plan):
        self.plan = plan

    async def run(self, plan, workspace):
        r = plan.request
        yield HollowEvent("text", r.session_id, r.request_id, {"ws": str(workspace)})


def ctx(session="s1", policy=None):
    return RequestContext(session, "r", Principal("u"), "deploy please", policy or Policy())


@pytest.fixture
def env(tmp_path):
    skills = tmp_path / "skills"
    mk(skills, "free")
    mk(skills, "denied", "closed")
    mk(skills, "asked", "needs_ok", "ask")
    mk(skills, "halting", "fatal", "halt")
    reg = GateRegistry()
    reg.gate("closed", message="office closed")(lambda g: False)
    reg.gate("needs_ok", message="needs ok")(lambda g: False)
    reg.gate("fatal", message="fatal")(lambda g: False)
    reg.gate("pre_ok")(lambda g: True)
    reg.gate("pre_bad", on_deny="halt", message="no precondition")(lambda g: False)
    store = InMemoryApprovalStore()
    cfg = HollowConfig(workspace_root=tmp_path / "ws")

    def build(router=None, preconditions=(), cfg=cfg):
        cfg = cfg.model_copy(update={"preconditions": list(preconditions)})
        engine = GateEngine(reg, store)
        return HollowRuntime(cfg, LocalSkillSource(skills), engine, router, FakeAdapter)

    return build, store, cfg


async def test_no_router_all_visible(env):
    build, _, _ = env
    plan = await build().preflight(ctx())
    assert {m.name for m in plan.visible_skills} == {"free", "denied", "asked", "halting"}
    assert not plan.halted


async def test_policy_hides_silently(env):
    build, _, _ = env
    plan = await build().preflight(ctx(policy=Policy(deny_skills=("den*",))))
    assert "denied" in plan.hidden_skills and not plan.context_notes
    assert "denied" not in {m.name for m in plan.visible_skills}


async def test_route_stage_deny_ask(env):
    build, _, _ = env
    rt = build(FakeRouter("free", "denied", "asked"))
    plan = await rt.preflight(ctx())
    assert {m.name for m in plan.visible_skills} == {"free", "halting"}
    assert plan.hidden_skills["denied"] == "office closed"
    assert any("office closed" in n for n in plan.context_notes)
    assert any("approved" in n for n in plan.context_notes)
    assert not plan.halted
    # approval pending in session s1; granting it makes the skill visible next request
    approvals = [a for a in await _approvals(rt, "s1")]
    assert len(approvals) == 1
    await rt.engine.approvals.decide(approvals[0].id, granted=True, decided_by="b")
    plan2 = await rt.preflight(ctx("s1"))
    assert "asked" in {m.name for m in plan2.visible_skills}
    plan3 = await rt.preflight(ctx("other"))
    assert "asked" in plan3.hidden_skills


async def _approvals(rt, sid):
    return await rt.engine.approvals.list_for_session(sid)


async def test_route_halt_and_precondition_halt(env):
    build, _, _ = env
    plan = await build(FakeRouter("halting")).preflight(ctx())
    assert plan.halted and plan.halt_reasons == ("fatal",)
    plan = await build(FakeRouter("free"), ["pre_ok", "pre_bad"]).preflight(ctx())
    assert plan.halted and plan.route is None and "no precondition" in plan.halt_reasons


async def test_router_failure_is_tolerated(env):
    build, _, _ = env

    class Bad:
        name = "bad"

        async def route(self, *a):
            raise RuntimeError("x")

    plan = await build(Bad()).preflight(ctx())
    assert not plan.halted and plan.route is None


async def test_run_events_and_materialize(env, tmp_path):
    build, _, cfg = env
    rt = build(FakeRouter("denied", "asked"))
    events = [e async for e in rt.run(ctx())]
    types = [e.type for e in events]
    assert types[0] == "plan" and "gate" in types and "approval_requested" in types
    assert types[-1] == "text"
    ws = cfg.workspace_root / "s1"
    assert rt.skills_dir(ws) == ws / ".claude" / "skills"
    assert sorted(p.name for p in rt.skills_dir(ws).iterdir()) == ["free", "halting"]
    # a skill hidden on a later turn is pruned
    rt2 = build(FakeRouter("halting"))  # halts; nothing materialized/changed
    assert [e.type for e in [e async for e in rt2.run(ctx())]][-2:] == ["halted", "done"]


async def test_run_unsafe_session(env):
    build, _, _ = env
    events = [e async for e in build().run(ctx("../evil"))]
    assert events[-1].type == "error"


async def test_concurrent_sessions(env):
    build, _, cfg = env
    rt = build(FakeRouter("asked"))

    async def go(s):
        return [e async for e in rt.run(ctx(s))]

    results = await asyncio.gather(*(go(f"s{i}") for i in range(5)))
    assert all(r[-1].type == "text" for r in results)
    ids = {e.data["approval_id"] for r in results for e in r if e.type == "approval_requested"}
    assert len(ids) == 5


def test_approval_ttl_config():
    from hollow.core.config import HollowConfig

    assert HollowConfig().rbac.approval_ttl_s == 7 * 24 * 3600
    assert HollowConfig.model_validate({"rbac": {"approval_ttl_s": 60}}).rbac.approval_ttl_s == 60


def test_env_overrides_for_container_urls():
    from hollow.core.config import HollowConfig, apply_env_overrides

    data = {
        "mcp_servers": [{"name": "tickets", "url": "http://localhost:8300/mcp"}],
        "identity": {"issuer": "http://localhost:8180/realms/hollow"},
    }
    env = {
        "HOLLOW_MCP_TICKETS_URL": "http://tickets:8300/mcp",
        "HOLLOW_IDENTITY_TOKEN_ENDPOINT": "http://keycloak:8080/t",
    }
    cfg = HollowConfig.model_validate(apply_env_overrides(data, env))
    assert cfg.mcp_servers[0].url == "http://tickets:8300/mcp"
    assert cfg.identity == {
        "issuer": "http://localhost:8180/realms/hollow",
        "token_endpoint": "http://keycloak:8080/t",
    }
    assert apply_env_overrides(data, {}) == data
