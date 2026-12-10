"""Host side of the MCP gateway: capability token + gateway info per turn, approval ids,
wait_for_user resume note, mounts."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from hollow.core.types import InvokeKind, InvokeRequest
from hollow.host.mount import mount_gateway
from hollow.identity import ActorSigner

from .test_host import ALICE, msg


async def test_turn_gets_capability_token_and_gateway_info(env):
    host, adapter = env.host(gateway_base_url="http://127.0.0.1:9999/")
    await host.invoke(msg("s1", "hi", "r1"))
    gw = adapter.runs[0]["extra"]["gateway"]
    assert gw["base_url"] == "http://127.0.0.1:9999" and gw["servers"] == []
    cap = host.tokens.verify(gw["token"])
    assert (cap.session_id, cap.request_id) == ("s1", "r1")
    assert adapter.runs[0]["extra"]["approval_ids"] == []


async def test_wait_for_user_is_noted_when_user_returns(env):
    host, adapter = env.host()
    host._on_wait_for_user("s1", "tickets", "whoami", None)  # type: ignore[arg-type]
    await host.invoke(msg("s1", "approver resumed", "r1"))  # no user token: nothing yet
    assert not any("retry it once" in n for n in adapter.runs[0]["notes"])
    assert host._waiting == {"s1": ["mcp__tickets__whoami"]}
    await host.invoke(msg("s1", "I am back", "r2", user_token="fresh"))
    notes = adapter.runs[1]["notes"]
    assert any("mcp__tickets__whoami" in n and "retry it once" in n for n in notes)
    assert host._waiting == {}
    await host.invoke(msg("s1", "again", "r3", user_token="fresh"))
    assert not any("retry it once" in n for n in adapter.runs[2]["notes"])


async def test_resume_without_token_does_not_clear_waiting(env):
    host, adapter = env.host()
    await host.invoke(msg("s1", "hi", "r1"))
    host._on_wait_for_user("s1", "tickets", "whoami", None)  # type: ignore[arg-type]
    await host.invoke(InvokeRequest(InvokeKind.RESUME, "s1", "r2", ALICE, prompt="cont"))
    assert host._waiting == {"s1": ["mcp__tickets__whoami"]}


async def test_mount_serves_gateway_and_jwks(env):
    signer = ActorSigner.generate()
    host, _ = env.host(signer=signer)
    app = FastAPI()
    mount_gateway(app, host)
    with TestClient(app) as c:
        assert c.get("/.well-known/hollow-jwks.json").json()["keys"][0]["kid"] == signer.kid
        r = c.post("/mcp/tickets", json={})
        assert r.status_code == 404  # tickets not configured in this env
        r = c.post("/mcp/skills", json={})
        assert r.status_code == 401  # configured name, no capability token
        assert r.headers["content-type"].startswith("application/problem+json")
    assert "tickets" not in host.gateway.servers
