"""CodexAdapter against the real host + gateway, with a scripted app-server playing the model."""

from __future__ import annotations

import json
from typing import Any

from hollow.adapters.codex.config import TOKEN_ENV
from hollow.core import approvals as _a  # noqa: F401
from hollow.core.rbac import decide

from .conftest import ALICE, MANAGER
from .fake_server import FakeAppServer


def text_of(res: Any) -> str:
    return "\n".join(getattr(b, "text", "") for b in res.content)


async def test_load_skill_then_gated_call_events_and_thread_persistence(rig):
    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        # not loaded yet: the gateway refuses with an actionable denial
        res = await srv.tool("fake", "whoami")
        assert res.is_error and "NOT LOADED" in text_of(res) and "ticket-admin" in text_of(res)
        res = await srv.tool("skills", "load_skill", {"skill": "ticket-admin"})
        assert not res.is_error and "Ticket admin" in text_of(res)
        res = await srv.tool("fake", "whoami")
        assert not res.is_error
        srv.say("done")
        srv.complete()

    rig.script = script
    types = await rig.invoke("close tickets", "r1")
    assert types[0] == "user_prompt" and types[-1] == "done"
    assert {"tool_use", "tool_result", "skill_loaded", "text"} <= set(types)
    uses = [e.data["name"] for e in await rig.events(type_="tool_use")]
    assert uses == [
        "mcp__fake__whoami",
        "mcp__skills__load_skill",
        "mcp__fake__whoami",
    ]
    results = [e.data["is_error"] for e in await rig.events(type_="tool_result")]
    assert results == [True, False, False]
    assert [e.data["skill"] for e in await rig.events(type_="skill_loaded")] == ["ticket-admin"]
    # thread started once, persisted in the session record
    (srv,) = rig.servers
    assert srv.methods().count("thread/start") == 1
    rec = await rig.stores.sessions.get("s1")
    assert rec.harness["codex_thread"] == srv.thread_id
    done = (await rig.events(type_="done"))[-1]
    assert done.data["codex_thread_id"] == srv.thread_id and not done.data["is_error"]


async def test_gateway_gets_the_capability_token_not_the_login(rig):
    seen: dict[str, Any] = {}

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        seen["token"] = srv.token
        srv.complete()

    rig.script = script
    await rig.invoke("hi", "r1")
    argv, env = rig.spawned[0]
    cap = rig.host.tokens.verify(env[TOKEN_ENV])
    assert (cap.session_id, cap.subject) == ("s1", "alice")
    # the child sees its private home and codex home, and nothing else from our environment
    assert env["CODEX_HOME"].endswith("codex-home") and env["HOME"].endswith("codex-home/home")
    assert set(env) <= {
        "PATH", "LANG", "LC_ALL", "TZ", "TMPDIR", "SSL_CERT_FILE", "NIX_SSL_CERT_FILE",
        "CODEX_HOME", "HOME", TOKEN_ENV,
    }  # fmt: skip
    assert not any(env[TOKEN_ENV] in a for a in argv)
    cfg = (rig.tmp / "codex-home" / "config.toml").read_text()
    assert env[TOKEN_ENV] not in cfg
    assert 'url = "http://gw.test/mcp/fake"' in cfg and 'url = "http://gw.test/mcp/skills"' in cfg
    assert "bearer_token_env_var" in cfg


async def test_pending_gate_ends_the_turn_and_resume_uses_the_same_thread(rig):
    state: dict[str, Any] = {"turn": 0}

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        state["turn"] += 1
        await srv.tool("skills", "load_skill", {"skill": "ticket-admin"})
        res = await srv.tool("fake", "echo", {"text": "hi"})
        if state["turn"] == 1:
            assert res.is_error and "WAITING FOR APPROVAL" in text_of(res)
            state["denial"] = text_of(res)
            srv.say("It is waiting for approval; I will stop here.")
        else:
            assert not res.is_error, text_of(res)
            srv.say("closed")
        srv.complete()

    rig.script = script
    types = await rig.invoke("echo hi", "r1")
    assert types[-1] == "done" and "approval_requested" in types
    (appr,) = await rig.stores.approvals.list_for_session("s1")
    assert appr.tool == "echo" or "echo" in str(appr.tool)
    first_thread = rig.servers[0].thread_id
    # the turn is over; nothing is held open
    assert rig.servers[0].closed
    # the manager grants it; the host continues the session
    await decide(rig.stores.approvals, appr.id, MANAGER, granted=True, hierarchy=rig.host.hierarchy)
    from hollow.core.types import InvokeKind, InvokeRequest

    await rig.host.invoke(
        InvokeRequest(InvokeKind.APPROVAL_DECIDED, "s1", "r2", ALICE, approval_id=appr.id)
    )
    srv2 = rig.servers[1]
    assert srv2.methods().count("thread/resume") == 1 and "thread/start" not in srv2.methods()
    assert srv2.requests("thread/resume")[0]["threadId"] == first_thread
    assert rig.downstream_seen and rig.downstream_seen[-1]["tool"] == "echo"
    assert not await rig.events(type_="error")
    prompts = [e.data for e in await rig.events(type_="user_prompt")]
    assert prompts[-1]["continuation"] is True
    turn_input = srv2.requests("turn/start")[0]["input"][0]["text"]
    assert "was granted" in turn_input


async def test_resume_failure_starts_a_new_thread_and_says_so(rig):
    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        srv.complete()

    rig.script = script
    await rig.invoke("one", "r1")
    rig.server_kw["resume_fails"] = True
    rig.server_kw["thread_id"] = "fresh-thread"
    await rig.invoke("two", "r2")
    srv2 = rig.servers[1]
    assert "thread/resume" in srv2.methods() and "thread/start" in srv2.methods()
    rec = await rig.stores.sessions.get("s1")
    assert rec.harness["codex_thread"] == "fresh-thread"
    texts = [e.data["text"] for e in await rig.events(type_="text")]
    assert any("could not be resumed" in t for t in texts)


async def test_not_logged_in_is_a_clear_error(rig):
    rig.script = None
    rig.server_kw["account"] = None
    types = await rig.invoke("hi", "r1")
    assert types[-1] == "done"
    (err,) = await rig.events(type_="error")
    assert "codex login" in err.data["message"] and "codex-home" in err.data["message"]
    assert "thread/start" not in rig.servers[0].methods()


async def test_native_skills_present_fail_closed(rig):
    rig.server_kw["skills"] = [{"name": "sneaky", "enabled": True}]
    await rig.invoke("hi", "r1")
    (err,) = await rig.events(type_="error")
    assert "sneaky" in err.data["message"]
    assert "turn/start" not in rig.servers[0].methods()


async def test_developer_instructions_list_visible_skills_and_notes(rig):
    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        srv.complete()

    rig.script = script
    await rig.invoke("hello there", "r1")
    (srv,) = rig.servers
    (start,) = srv.requests("thread/start")
    di = start["developerInstructions"]
    assert "load_skill" in di and "- ticket-admin: Close stale tickets." in di
    assert start["approvalPolicy"] == "on-request" and start["sandbox"] == "read-only"
    assert start["cwd"].endswith("/ws/s1")
    assert json.dumps(srv.requests("turn/start")[0]["input"][0]["text"]) == '"hello there"'


async def test_halted_gateway_event_interrupts_the_turn(rig):
    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        srv.notify("item/started", turnId="turn-1", item={"type": "agentMessage", "id": "x"})
        await srv.tool("skills", "load_skill", {"skill": "ticket-admin"})
        # a gate halts the request (simulate the gateway's halted event via the live turn)
        live = rig.adapter.live_turn("s1")
        live.emit("halted", reasons=["stop"], problems=[])
        import asyncio

        for _ in range(100):
            if "turn/interrupt" in srv.methods():
                break
            await asyncio.sleep(0.01)
        srv.complete("interrupted")

    rig.script = script
    types = await rig.invoke("go", "r1")
    assert "halted" in types
    done = (await rig.events(type_="done"))[-1]
    assert done.data["halted"] is True


async def test_no_auth_material_is_logged_stored_or_written(rig, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    home = rig.tmp / "codex-home"
    home.mkdir(mode=0o700)
    (home / "auth.json").write_text('{"tokens": {"access_token": "LOGIN-SECRET-xyz"}}')
    captured: dict[str, str] = {}

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        captured["token"] = srv.token
        await srv.tool("skills", "load_skill", {"skill": "ticket-admin"})
        srv.complete()

    rig.script = script
    await rig.invoke("hi", "r1")
    rig.script = None
    rig.server_kw["account"] = None  # and the error path
    await rig.invoke("again", "r2")
    haystack = [r.getMessage() + str(r.exc_text) for r in caplog.records]
    haystack += [json.dumps(dict(e.data), default=str) for e in await rig.events()]
    haystack += [(home / "config.toml").read_text()]
    haystack += [" ".join(a) for a, _ in rig.spawned]
    blob = "\n".join(haystack)
    assert captured["token"] and captured["token"] not in blob
    assert "LOGIN-SECRET" not in blob and "access_token" not in blob
    assert "auth.json" not in " ".join(r.name + r.getMessage() for r in caplog.records)


async def test_failed_turn_reports_one_error_and_retries_are_silent(rig):
    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        srv.notify("error", turnId="turn-1", willRetry=True, error={"message": "Reconnecting 1/5"})
        srv.notify("mcpServer/startupStatus/updated", name="tickets", status="failed", error="x")
        srv.notify("error", turnId="turn-1", willRetry=False, error={"message": "401 nope"})
        srv.complete("failed", error={"message": "401 nope"})

    rig.script = script
    types = await rig.invoke("hi", "r1")
    assert types[-1] == "done"
    assert [e.data["message"] for e in await rig.events(type_="error")] == ["401 nope"]
    texts = [e.data["text"] for e in await rig.events(type_="text")]
    assert any("'tickets' could not be reached" in t for t in texts)
    assert (await rig.events(type_="done"))[-1].data["is_error"] is True
