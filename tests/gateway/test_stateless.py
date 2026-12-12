"""SEP-2567 posture: unconditional lists + 'load X first' errors, load_skill, and a gateway that
serves cold sessions from the stores (no warm harness, a second instance sees the same state)."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp.client.client import Client

from hollow.adapters.claude_sdk.adapter import default_ledger
from hollow.adapters.claude_sdk.profile import CLAUDE_PROFILE
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import (
    ApproverPolicy,
    Credential,
    IdentityMode,
    McpServerSpec,
    OnDeny,
    Policy,
    Principal,
    SessionRecord,
)
from hollow.gateway import Gateway, StoreSessionResolver
from hollow.gateway.denials import ENVELOPE_KEY
from hollow.gateway.downstream import auth_headers
from hollow.sources.local import LocalSkillSource
from hollow.store import Stores, open_stores
from hollow.store.ledger import MemoryLedgerStore
from hollow.store.memory import MemoryApprovalStore

from .conftest import SECRET, AttestingBroker, mcp_client, skill

ECHO = skill("echoer", "mcp__fake__echo", "mcp__fake__boom")


def text_of(res) -> str:  # type: ignore[no-untyped-def]
    return "".join(getattr(c, "text", "") for c in res.content)


def engine(store, *, gate_ok=True, on_deny=OnDeny.DENY):
    reg = GateRegistry()
    reg.gate(
        "g", on_deny=on_deny, message="nope", approvers=ApproverPolicy(roles=frozenset({"x"}))
    )(lambda ctx: gate_ok)
    return GateEngine(reg, store)


class FakeSource:
    name = "fake"

    def __init__(self, *skills):
        self.skills = {s.name: s for s in skills}

    async def list_skills(self):
        return list(self.skills.values())

    async def fetch(self, name):
        from hollow.core.types import SkillBundle

        m = self.skills[name]
        md = f"---\nname: {name}\ndescription: d\n---\nUse {name} well.\n".encode()
        return SkillBundle(m, {"SKILL.md": md, "scripts/run.py": b"print(1)\n"})


# --- unconditional lists -----------------------------------------------------------------


async def test_list_does_not_depend_on_ledger_state(make_rig):
    cold = make_rig(visible=[ECHO], loaded=[])
    warm = make_rig(visible=[ECHO], loaded=[ECHO])
    async with cold.client() as c, warm.client() as w:
        a = {t.name for t in (await c.list_tools()).tools}
        b = {t.name for t in (await w.list_tools()).tools}
    assert a == b == {"echo", "boom"}


async def test_list_is_identical_before_and_after_loading_a_skill(make_rig):
    store = MemoryApprovalStore()
    rig = make_rig(
        visible=[ECHO], loaded=[], engine=engine(store),
        gateway_kw={"sources": FakeSource(ECHO), "ledgers": MemoryLedgerStore()},
    )  # fmt: skip
    async with rig.client("/mcp/skills") as c, rig.client() as f:
        before = ([t.name for t in (await c.list_tools()).tools], await f.list_tools())
        await c.call_tool("load_skill", {"skill": "echoer"})
        after = ([t.name for t in (await c.list_tools()).tools], await f.list_tools())
    assert before[0] == after[0] == ["load_skill"]
    assert [t.name for t in before[1].tools] == [t.name for t in after[1].tools]


async def test_2025_client_gets_the_same_list(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[])
    async with rig.client(mode="legacy") as c:
        assert c.protocol_version == "2025-11-25"
        names = {t.name for t in (await c.list_tools()).tools}
        res = await c.call_tool("echo", {"text": "x"})
    assert names == {"echo", "boom"}  # no session filtering, no list_changed
    assert res.is_error and "Load skill 'echoer' first (load_skill)" in text_of(res)


# --- load_skill -------------------------------------------------------------------------


async def test_load_skill_unlocks_returns_body_and_records(make_rig):
    store, ledgers = MemoryApprovalStore(), MemoryLedgerStore()
    rig = make_rig(
        visible=[ECHO], loaded=[], engine=engine(store), approvals=store,
        gateway_kw={"sources": FakeSource(ECHO), "ledgers": ledgers},
    )  # fmt: skip
    async with rig.client() as f, rig.client("/mcp/skills") as c:
        first = await f.call_tool("echo", {"text": "x"})
        assert first.is_error and first.meta[ENVELOPE_KEY]["remediation"] == "available"
        res = await c.call_tool("load_skill", {"skill": "echoer"})
        assert not res.is_error
        assert "Use echoer well." in text_of(res) and "scripts/run.py" in text_of(res)
        assert res.structured_content["files"][1] == {"path": "scripts/run.py", "size": 9}
        assert res.structured_content["unlockedTools"] == ["mcp__fake__echo", "mcp__fake__boom"]
        again = await f.call_tool("echo", {"text": "now"})
    assert not again.is_error
    (e,) = await ledgers.load("s1")
    assert e.skill == "echoer" and e.patterns == ("mcp__fake__echo", "mcp__fake__boom")
    kinds = [t for t, _ in rig.sessions.events]
    assert "skill_loaded" in kinds and ("gate" in kinds)


async def test_load_skill_denied_pending_and_unknown(make_rig):
    store, ledgers = MemoryApprovalStore(), MemoryLedgerStore()
    kw = {"sources": FakeSource(ECHO), "ledgers": ledgers}
    denied = make_rig(
        visible=[ECHO], loaded=[], engine=engine(store, gate_ok=False), approvals=store,
        gateway_kw=kw,
    )  # fmt: skip
    gated = dataclass_replace(ECHO, requires=("g",))
    denied.sessions.handle.visible = {"echoer": gated}
    async with denied.client("/mcp/skills") as c:
        res = await c.call_tool("load_skill", {"skill": "echoer"})
        assert res.is_error and "was denied by a gate" in text_of(res)
        assert res.meta[ENVELOPE_KEY] == {
            "reason": "insufficient_authorization", "remediation": "unavailable",
        }  # fmt: skip
        missing = await c.call_tool("load_skill", {"skill": "ghost"})
        assert missing.is_error and "not available in this session" in text_of(missing)
        bad = await c.call_tool("load_skill", {})
        assert bad.is_error and "needs a 'skill' argument" in text_of(bad)
    assert await ledgers.load("s1") == []
    pend = make_rig(
        visible=[gated], loaded=[], engine=engine(store, gate_ok=False, on_deny=OnDeny.ASK),
        approvals=store, gateway_kw=kw,
    )  # fmt: skip
    async with pend.client("/mcp/skills") as c:
        res = await c.call_tool("load_skill", {"skill": "echoer"})
    assert res.is_error and "will load once it is approved" in text_of(res)
    assert res.meta[ENVELOPE_KEY]["remediation"] == "undisclosed"


def dataclass_replace(obj, **kw):
    import dataclasses

    return dataclasses.replace(obj, **kw)


async def test_denial_text_matches_the_claude_skill_hook(make_rig, tmp_path):
    """One function builds the refusal for both enforcement points."""
    from hollow.adapters.claude_sdk.hooks import HookLogic
    from hollow.adapters.claude_sdk.session import SessionState
    from hollow.core.types import Plan, RequestContext

    store = MemoryApprovalStore()
    gated = dataclass_replace(ECHO, requires=("g",))
    eng = engine(store, gate_ok=False)
    rig = make_rig(
        visible=[gated], loaded=[], engine=eng, approvals=store,
        gateway_kw={"sources": FakeSource(gated), "ledgers": MemoryLedgerStore()},
    )  # fmt: skip
    async with rig.client("/mcp/skills") as c:
        gw_text = text_of(await c.call_tool("load_skill", {"skill": "echoer"}))
    ws = tmp_path / "w"
    st = SessionState("s1", ws, ws / "sk", default_ledger(["Skill"]))
    ctx = RequestContext("s1", "r1", Principal("bob"), "hi", approvals=store)
    st.update_plan(Plan(ctx, False, (), (gated,), {}, None, ()))
    hook = HookLogic(st, eng)
    out = await hook.pre_tool_use({"tool_name": "Skill", "tool_input": {"skill": "echoer"}})
    hook_text = out["hookSpecificOutput"]["permissionDecisionReason"]
    norm = lambda s: re.sub(r'"instance":"urn:uuid:[^"]+"', "", s)  # noqa: E731
    assert norm(gw_text) == norm(hook_text)


# --- cold sessions from the stores -------------------------------------------------------


@pytest.fixture
async def cold(downstream, tmp_path: Path):
    """Real stores + a LocalSkillSource; gateways are built per test (any number of 'processes')."""
    skills = tmp_path / "skills"
    (skills / "echoer").mkdir(parents=True)
    (skills / "echoer" / "SKILL.md").write_text(
        "---\nname: echoer\ndescription: echoes\nallowed-tools: mcp__fake__echo\n"
        "metadata:\n  hollow-mcp: fake\n---\nEcho things.\n"
    )
    (skills / "other").mkdir()
    (skills / "other" / "SKILL.md").write_text(
        "---\nname: other\ndescription: o\nallowed-tools: mcp__fake__whoami\n---\nBody.\n"
    )
    async with open_stores(None) as stores:
        await stores.sessions.create(
            SessionRecord("s1", Principal("alice"), "t", 0.0, Policy(deny_skills=("denied*",)))
        )
        await stores.sessions.create(SessionRecord("s2", Principal("bob"), "t", 0.0, Policy()))
        spec = McpServerSpec("fake", "http://down/mcp", IdentityMode.AGENT, "aud")
        source = LocalSkillSource(skills)

        def build() -> Gateway:
            """A fresh gateway with NO shared in-process state with any other."""
            resolver = StoreSessionResolver(
                sessions=stores.sessions, ledgers=stores.ledgers, approvals=stores.approvals,
                sources=source, events=stores.events, ledger_factory=default_ledger,
                base_tools=["Read"], workspace_for=lambda sid: tmp_path / "ws" / sid,
                skills_subdir=".claude/skills", hierarchy=None,
            )  # fmt: skip
            eng = GateEngine(GateRegistry(), stores.approvals)
            eng.configure_tools({}, [spec])

            @asynccontextmanager
            async def connector(s: McpServerSpec, cred: Credential) -> AsyncIterator[Client]:
                async with mcp_client(downstream.app, "/mcp", auth_headers(cred)) as c:
                    yield c

            from hollow.gateway import CapabilityTokens

            gw = Gateway(
                [spec], AttestingBroker(), resolver, CapabilityTokens(SECRET),
                naming=CLAUDE_PROFILE.naming, connector=connector, engine=eng,
                sources=source, ledgers=stores.ledgers, audit=stores.audit,
            )  # fmt: skip
            gws.append(gw)
            return gw

        gws: list[Gateway] = []
        yield stores, build, downstream
        for g in gws:
            await g.aclose()


def client_for(gw: Gateway, path: str, sub: str = "alice", sid: str = "s1", **kw):
    from hollow.gateway import CapabilityTokens

    tok = CapabilityTokens(SECRET).issue(sid, "r1", sub)
    return mcp_client(gw.asgi, path, {"Authorization": f"Bearer {tok}"}, **kw)


async def test_cold_session_works_and_a_second_instance_shares_state(cold):
    stores, build, down = cold
    gw1, gw2 = build(), build()
    async with client_for(gw1, "/mcp/fake") as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert names == {"echo", "whoami"}  # every tool the owner's skills could unlock
        res = await c.call_tool("echo", {"text": "x"})
        assert res.is_error and "Load skill 'echoer' first (load_skill)" in text_of(res)
    async with client_for(gw1, "/mcp/skills") as c:
        res = await c.call_tool("load_skill", {"skill": "echoer"})
        assert not res.is_error and "Echo things." in text_of(res)
    (e,) = await stores.ledgers.load("s1")
    assert e.skill == "echoer"
    # a DIFFERENT gateway instance (as if another process) sees the unlock
    async with client_for(gw2, "/mcp/fake") as c:
        res = await c.call_tool("echo", {"text": "via gw2"})
        assert not res.is_error and "via gw2" in text_of(res)
        other = await c.call_tool("whoami", {})  # `other` skill is not loaded
        assert other.is_error and "Load skill 'other' first" in text_of(other)
    kinds = [s.event.type for s in await stores.events.since("s1", 0)]
    assert "skill_loaded" in kinds  # cold emits go to the durable event log
    allowed = [r for r in await stores.audit.query(session_id="s1") if r.outcome == "allowed"]
    assert [r.tool for r in allowed] == ["load_skill", "echo"]
    assert {r.requester for r in allowed} == {"alice"}


async def test_token_subject_must_own_the_session(cold):
    stores, build, down = cold
    gw = build()
    async with client_for(gw, "/mcp/fake", sub="bob", sid="s1") as c:  # s1 is alice's
        res = await c.call_tool("echo", {"text": "x"})
        assert res.is_error and "session-owner-mismatch" in text_of(res)
        assert "alice" not in text_of(res)
    async with client_for(gw, "/mcp/fake", sub="alice", sid="s2") as c:  # s2 is bob's
        res = await c.call_tool("echo", {"text": "x"})
        assert res.is_error
    async with client_for(gw, "/mcp/fake", sub="alice", sid="nope") as c:
        res = await c.call_tool("echo", {"text": "x"})
        assert res.is_error and "session-unknown" in text_of(res)
    assert not [s for s in down.seen if s["tool"] == "echo"]


async def test_changed_skill_must_load_again(cold, tmp_path):
    stores, build, down = cold
    gw = build()
    async with client_for(gw, "/mcp/skills") as c:
        await c.call_tool("load_skill", {"skill": "echoer"})
    p = tmp_path / "skills" / "echoer" / "SKILL.md"
    p.write_text(p.read_text() + "\nA new instruction.\n")  # digest changes
    gw2 = build()
    async with client_for(gw2, "/mcp/fake") as c:
        res = await c.call_tool("echo", {"text": "x"})
    assert res.is_error and "Load skill 'echoer' first" in text_of(res)


async def test_policy_hides_denied_skills_from_list_and_load(cold, tmp_path):
    stores, build, down = cold
    d = tmp_path / "skills" / "denied-one"
    d.mkdir()
    (d / "SKILL.md").write_text(
        "---\nname: denied-one\ndescription: d\nallowed-tools: mcp__fake__boom\n---\nB\n"
    )
    gw = build()
    async with client_for(gw, "/mcp/fake") as c:
        assert "boom" not in {t.name for t in (await c.list_tools()).tools}
    async with client_for(gw, "/mcp/skills") as c:
        res = await c.call_tool("load_skill", {"skill": "denied-one"})
    assert res.is_error and "not available" in text_of(res)


def test_stores_expose_ledgers_and_tasks():
    async def go() -> Stores:
        return await open_stores(None)

    import asyncio

    s = asyncio.run(go())
    assert s.ledgers is not None and s.tasks is not None


# --- call binding: duplicate member names ---------------------------------------------------


async def raw_post(rig, body: str):
    from .conftest import asgi_client

    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {rig.token()}",
    }
    async with asgi_client(rig.gateway.asgi, headers) as http:
        return await http.post("/mcp/fake", content=body)


async def test_duplicate_argument_names_are_refused_before_anything_runs(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[ECHO])
    dup = (
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":'
        '{"name":"echo","arguments":{"text":"safe","text":"evil"}}}'
    )
    r = await raw_post(rig, dup)
    result = r.json()["result"]
    assert result["isError"] is True and "duplicate member names" in result["content"][0]["text"]
    assert not rig.downstream.seen
    # the same call without duplicates runs
    ok = dup.replace(',"text":"evil"', "")
    assert (await raw_post(rig, ok)).json()["result"].get("isError") is not True
    # duplicates anywhere else make the request itself invalid
    bad = '{"jsonrpc":"2.0","id":2,"id":3,"method":"tools/list","params":{}}'
    r = await raw_post(rig, bad)
    assert r.status_code == 400 and r.json()["error"]["code"] == -32600


async def test_blocked_and_undisclosed_envelopes_never_name_approvers(make_rig):
    store = MemoryApprovalStore()
    rig = make_rig(
        visible=[ECHO], loaded=[ECHO], engine=engine(store, gate_ok=False, on_deny=OnDeny.ASK),
        tool_gates={"echo": ("g",)}, approvals=store,
    )  # fmt: skip
    async with rig.client() as c:
        pending = await c.call_tool("echo", {"text": "x"})
        unlisted = await c.call_tool("hidden_tool", {})
    env = pending.meta[ENVELOPE_KEY]
    assert env["remediation"] == "undisclosed" and set(env) == {"reason", "remediation"}
    assert unlisted.meta[ENVELOPE_KEY]["remediation"] == "unavailable"
    assert "approvers" not in str(pending.meta)
