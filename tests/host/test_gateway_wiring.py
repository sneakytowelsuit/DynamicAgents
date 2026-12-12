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
    assert (cap.session_id, cap.request_id, cap.subject) == ("s1", "r1", "alice")
    assert adapter.runs[0]["extra"]["approval_ids"] == []


async def waiting(env, **kw):
    return await env.stores.notifications.list("alice", {"alice"}, **kw)


async def test_wait_for_user_is_noted_when_user_returns(env):
    host, adapter = env.host()
    await host.invoke(msg("s1", "hi", "r0"))  # creates the session (owner alice)
    host._on_wait_for_user("s1", "tickets", "whoami", None)  # type: ignore[arg-type]
    await host.flush_notifications()
    (n,) = await waiting(env)  # the owner's bell: "session s1 needs you"
    assert n.type == "waiting_for_user" and n.session_id == "s1" and n.recipient == "alice"
    assert n.data["calls"] == ["mcp__tickets__whoami"]
    assert n.dedupe_key == "wait:s1:mcp__tickets__whoami"
    await host.invoke(msg("s1", "approver resumed", "r1"))  # no user token: nothing yet
    assert not any("retry it once" in n for n in adapter.runs[1]["notes"])
    assert len(await waiting(env)) == 1
    await host.invoke(msg("s1", "I am back", "r2", user_token="fresh"))
    notes = adapter.runs[2]["notes"]
    assert any("mcp__tickets__whoami" in n and "retry it once" in n for n in notes)
    assert await waiting(env) == []  # resolved: hidden
    assert len(await waiting(env, include_resolved=True)) == 1
    await host.invoke(msg("s1", "again", "r3", user_token="fresh"))
    assert not any("retry it once" in n for n in adapter.runs[3]["notes"])


async def test_waiting_survives_a_restart_and_renotifies_after_resolution(env):
    host, adapter = env.host()
    await host.invoke(msg("s1", "hi", "r0"))
    host._on_wait_for_user("s1", "tickets", "whoami", None)  # type: ignore[arg-type]
    host._on_wait_for_user("s1", "tickets", "whoami", None)  # duplicate: still one
    await host.flush_notifications()
    assert len(await waiting(env)) == 1
    host2, adapter2 = env.host()  # a new process over the same stores
    await host2.invoke(msg("s1", "back", "r1", user_token="fresh"))
    assert any("retry it once" in n for n in adapter2.runs[0]["notes"])
    host2._on_wait_for_user("s1", "tickets", "whoami", None)  # waits AGAIN later
    await host2.flush_notifications()
    assert len(await waiting(env)) == 1  # a fresh, unresolved notification
    await host2.invoke(msg("s1", "back again", "r2", user_token="fresh"))
    assert any("retry it once" in n for n in adapter2.runs[1]["notes"])


async def test_resume_without_token_does_not_clear_waiting(env):
    host, adapter = env.host()
    await host.invoke(msg("s1", "hi", "r1"))
    host._on_wait_for_user("s1", "tickets", "whoami", None)  # type: ignore[arg-type]
    await host.flush_notifications()
    await host.invoke(InvokeRequest(InvokeKind.RESUME, "s1", "r2", ALICE, prompt="cont"))
    assert len(await waiting(env)) == 1


async def test_wait_for_unknown_session_is_ignored(env):
    host, _ = env.host()
    host._on_wait_for_user("nope", "tickets", "whoami", None)  # type: ignore[arg-type]
    await host.flush_notifications()
    assert await env.stores.notifications.list("alice", {"alice"}) == []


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
