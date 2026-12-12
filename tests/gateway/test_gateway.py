"""Gateway behaviour against a fake downstream MCP server."""

from __future__ import annotations

import json

import httpx2
import pytest
from mcp.shared.exceptions import MCPError

from hollow.core.types import ApproverPolicy, IdentityMode
from hollow.gateway import args_digest
from hollow.gateway.denials import ENVELOPE_KEY
from hollow.gateway.tokens import CapabilityTokens
from hollow.store.memory import MemoryApprovalStore

from .conftest import SECRET, asgi_client, skill

ECHO = skill("echoer", "mcp__fake__echo", "mcp__fake__boom")
WHO = skill("who", "mcp__fake__whoami")


def text_of(res) -> str:  # type: ignore[no-untyped-def]
    return "".join(getattr(c, "text", "") for c in res.content)


async def test_list_is_filtered_by_visible_skills_and_ledger(make_rig):
    rig = make_rig(visible=[ECHO, WHO], loaded=[ECHO])
    async with rig.client() as c:
        names = {t.name for t in (await c.list_tools()).tools}
    # echo/boom: ledger permits; whoami: a visible-but-unloaded skill names it; hidden_tool: nobody
    assert names == {"echo", "boom", "whoami"}
    rig2 = make_rig(visible=[ECHO], loaded=[ECHO])
    async with rig2.client() as c:
        assert {t.name for t in (await c.list_tools()).tools} == {"echo", "boom"}


async def test_catalog_is_cached(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[ECHO])
    async with rig.client() as c:
        await c.list_tools()
    async with rig.client() as c:
        await c.list_tools()
    # one catalog fetch for two lists (agent-mode credential, not the user's)
    assert [m for _, _, m in rig.broker.calls] == [IdentityMode.AGENT]


async def test_call_forwards_with_credential_and_audits(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[ECHO])
    async with rig.client() as c:
        res = await c.call_tool("echo", {"text": "hi"})
    assert not res.is_error and "hi" in text_of(res)
    seen = rig.downstream.seen[-1]
    assert seen["authorization"] == "Bearer static-user"
    (rec,) = await rig.audit.query(session_id="s1")
    assert (rec.server, rec.tool, rec.outcome, rec.skill) == ("fake", "echo", "allowed", "echoer")
    assert rec.requester == "bob" and rec.acting_as == "bob"
    assert rec.identity_mode is IdentityMode.USER
    assert rec.args_digest == args_digest({"text": "hi"}) and len(rec.args_digest) == 64
    assert rec.token_jti.startswith("static-user-") and rec.request_id == "r1"
    assert "hi" not in json.dumps(rec.problem or {})  # args are digested, never stored


async def test_attestation_header_and_approvals_forwarded(make_rig):
    store = MemoryApprovalStore()
    a = await store.request(
        session_id="s1", skill="echoer", gate="g", reason="r", requested_by="bob",
        approvers=ApproverPolicy(),
    )  # fmt: skip
    await store.decide(a.id, granted=True, decided_by="mia")
    rig = make_rig(
        visible=[ECHO],
        loaded=[ECHO],
        approvals=store,
        tool_identity={"echo": IdentityMode.AGENT_FOR_USER},
    )
    async with rig.client() as c:
        await c.call_tool("echo", {"text": "x"})
    assert rig.downstream.seen[-1]["x-hollow-actor"] == f"att-for-bob-['{a.id}']"
    (rec,) = await rig.audit.query(session_id="s1")
    assert rec.identity_mode is IdentityMode.AGENT_FOR_USER
    assert rec.approval_ids == (a.id,) and rec.approvers == ("mia",)
    assert rec.actor == "hollow-agent" and rec.acting_as == "bob"


async def test_ledger_denial(make_rig):
    rig = make_rig(visible=[ECHO, WHO], loaded=[ECHO])  # `who` is visible but NOT loaded
    async with rig.client() as c:
        res = await c.call_tool("whoami", {})
    assert res.is_error
    txt = text_of(res)
    assert txt.startswith("NOT LOADED: Load skill 'who' first (load_skill)")
    assert "skill-not-loaded" in txt and "problem+json:" in txt
    assert not rig.downstream.seen
    (rec,) = await rig.audit.query(session_id="s1")
    assert rec.outcome == "denied" and rec.problem["type"].endswith("skill-not-loaded")
    ev = [d for t, d in rig.sessions.events if t == "gate"]
    assert ev and ev[0]["problem"]["type"].endswith("skill-not-loaded")
    # SEP-2643 envelope: a remedy exists and the hint names load_skill and the skill
    env = res.meta[ENVELOPE_KEY]
    assert env["reason"] == "insufficient_authorization" and env["remediation"] == "available"
    assert env["remediationHints"] == [
        {"type": "hollow.load_skill", "tool": "load_skill", "arguments": {"skill": "who"}}
    ]


async def test_unreferenced_tool_denied(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[ECHO])
    async with rig.client() as c:
        res = await c.call_tool("hidden_tool", {})
    assert res.is_error and "tool-not-permitted" in text_of(res)


async def test_wait_for_user_problem(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[ECHO], user_token=None)  # resumed by an approver
    async with rig.client() as c:
        res = await c.call_tool("echo", {"text": "x"})
    assert res.is_error
    txt = text_of(res)
    assert txt.startswith("WAITING FOR THE USER TO SIGN IN")
    assert "problem+json:" in txt and "waiting-for-user" in txt
    assert not rig.downstream.seen
    assert rig.waits == [("s1", "fake", "echo")]
    ev = [d for t, d in rig.sessions.events if t == "gate"]
    assert ev[0]["wait_for_user"] is True and ev[0]["problem"]["type"].endswith("waiting-for-user")
    (rec,) = await rig.audit.query(session_id="s1")
    assert rec.outcome == "denied" and rec.acting_as is None


async def test_credential_unavailable_not_waiting(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[ECHO], identity=IdentityMode.USER_CONNECTED)
    async with rig.client() as c:
        res = await c.call_tool("echo", {"text": "x"})
    assert res.is_error and text_of(res).startswith("TOOL UNAVAILABLE")
    assert rig.waits == []


async def test_downstream_tool_error_is_audited_as_error(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[ECHO])
    async with rig.client() as c:
        res = await c.call_tool("boom", {})
    assert res.is_error and "kaboom" in text_of(res)
    (rec,) = await rig.audit.query(session_id="s1")
    assert rec.outcome == "error" and "kaboom" in rec.problem["detail"]


async def test_downstream_unreachable(make_rig, monkeypatch):
    rig = make_rig(visible=[ECHO], loaded=[ECHO])

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def dead(spec, cred):
        raise ConnectionError("refused")
        yield  # pragma: no cover

    rig.gateway.connector = dead
    async with rig.client() as c:
        res = await c.call_tool("echo", {"text": "x"})
    assert res.is_error and "did not complete" in text_of(res)
    (rec,) = await rig.audit.query(session_id="s1")
    assert rec.outcome == "error"


# -- capability tokens ----------------------------------------------------------------


async def post_list(rig, token: str | None, path="/mcp/fake") -> httpx2.Response:
    headers = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    async with asgi_client(rig.gateway.asgi, headers) as http:
        return await http.post(
            path, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        )


async def test_token_missing_or_garbage(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[ECHO])
    for tok in (None, "nonsense", "v1.e30.AAAA"):
        r = await post_list(rig, tok)
        assert r.status_code == 401, tok
        assert r.headers["content-type"].startswith("application/problem+json")


async def test_token_expired_and_wrong_secret(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[ECHO])
    old = CapabilityTokens(SECRET).issue("s1", "r1", "bob", ttl_s=-5)
    assert (await post_list(rig, old)).status_code == 401
    other = CapabilityTokens("another-secret").issue("s1", "r1", "bob")
    assert (await post_list(rig, other)).status_code == 401
    tampered = rig.token("s1").rsplit(".", 1)[0] + ".AAAA"
    assert (await post_list(rig, tampered)).status_code == 401


async def test_token_for_other_session_cannot_reach_this_one(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[ECHO])  # warm session is s1
    async with rig.client(token=rig.token("s2")) as c:
        res = await c.call_tool("echo", {"text": "x"})
    # s2 is not a session of this owner: refused, and nothing reached the downstream
    assert res.is_error and "session-unknown" in text_of(res)
    assert not rig.downstream.seen
    (rec,) = await rig.audit.query(session_id="s2")
    assert rec.outcome == "denied" and rec.requester == "unknown"


async def test_cold_session_list_and_call(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[ECHO])
    rig.sessions.handle = None
    async with rig.client() as c:
        with pytest.raises(MCPError, match="no such session"):
            await c.list_tools()
        res = await c.call_tool("echo", {"text": "x"})
    assert res.is_error and "session-unknown" in text_of(res)


async def test_unknown_server_path(make_rig):
    rig = make_rig(visible=[ECHO], loaded=[ECHO])
    assert (await post_list(rig, rig.token(), "/mcp/nope")).status_code == 404
