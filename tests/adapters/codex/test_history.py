"""Codex built-ins write the Dogwood event history like Claude's (docs/policy-dogwood.md):
a `request` when the guard accepts, a `response` / `error` when the item completes."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from hollow.core.config import HistoryConfig, HollowConfig
from hollow.policy.dogwood import bind_history, register_dogwood_gates
from hollow.policy.history import HistoryRecorder
from hollow.store.history import MemoryHistoryStore

from .fake_server import FakeAppServer

CFG = HistoryConfig.model_validate(
    {
        "record_fields": {"Bash": ["command"], "Edit": ["file_path"]},
        "tags": {
            "secret": {"tool": "Bash", "field": "command", "glob": ["cat **/.env"]},
            "egress": {"tool": "Bash", "field": "command", "glob": ["curl **"]},
            "secret_edit": {"tool": "Edit", "field": "file_path", "glob": ["**/.env"]},
        },
    }
)
ROOT = Path(__file__).resolve().parents[3]
CMD = "item/commandExecution/requestApproval"
FILE = "item/fileChange/requestApproval"


def setup(rig, *, history: bool = True) -> MemoryHistoryStore:
    rig.adapter.settings = replace(rig.adapter.settings, shell="read-only")
    store = MemoryHistoryStore()
    if history:
        rec = HistoryRecorder(store, CFG, harness="codex")
        rig.adapter.bind_history(rec)
        rig.host.gateway.history = rec  # the host shares one recorder with both
    return store


def command_done(srv: FakeAppServer, iid: str, command: str, code: int) -> None:
    srv.notify(
        "item/completed",
        turnId="turn-1",
        item={
            "type": "commandExecution", "id": iid, "command": command,
            "status": "completed" if code == 0 else "failed",
            "exitCode": code, "aggregatedOutput": "",
        },
    )  # fmt: skip


def shape(events) -> list[tuple[str, str, str]]:
    return [(e.action, e.kind, e.status) for e in events]


async def test_an_accepted_command_is_a_request_then_a_response(rig):
    store = setup(rig)

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        await srv.tool("skills", "load_skill", {"skill": "shell-skill"})
        await srv.ask(CMD, command="/bin/bash -lc 'echo hi'", itemId="c1")
        command_done(srv, "c1", "echo hi", 0)
        srv.complete()

    rig.script = script
    await rig.invoke("go", "r1")
    events = [e for e in await store.query() if e.action == "Bash"]
    assert shape(events) == [("Bash", "request", "allowed"), ("Bash", "response", "ok")]
    assert events[0].harness == "codex" and events[0].principal == "alice"
    assert events[1].fields == {"command": "echo hi"}  # the unwrapped command the gates saw
    assert events[0].call_key == events[1].call_key


async def test_a_failed_command_is_an_error(rig):
    store = setup(rig)

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        await srv.tool("skills", "load_skill", {"skill": "shell-skill"})
        await srv.ask(CMD, command="echo hi", itemId="c1")
        command_done(srv, "c1", "echo hi", 2)
        srv.complete()

    rig.script = script
    await rig.invoke("go", "r1")
    events = [e for e in await store.query() if e.action == "Bash"]
    assert shape(events) == [("Bash", "request", "allowed"), ("Bash", "error", "error")]


async def test_a_file_change_is_recorded_as_edit(rig):
    store = setup(rig)
    ws = rig.tmp / "ws" / "s1"
    item = {
        "type": "fileChange", "id": "f1", "status": "inProgress",
        "changes": [{"path": str(ws / ".env"), "kind": {"type": "add"}, "diff": ""}],
    }  # fmt: skip

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        await srv.tool("skills", "load_skill", {"skill": "shell-skill"})
        srv.notify("item/started", turnId="turn-1", item=item)
        await srv.ask(FILE, itemId="f1")
        srv.notify("item/completed", turnId="turn-1", item={**item, "status": "completed"})
        srv.complete()

    rig.script = script
    await rig.invoke("go", "r1")
    events = [e for e in await store.query() if e.action == "Edit"]
    assert shape(events) == [("Edit", "request", "allowed"), ("Edit", "response", "ok")]
    assert events[1].tags == ("secret_edit",)


async def test_a_declined_call_leaves_nothing_as_on_the_claude_path(rig):
    store = setup(rig)

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        await srv.ask(CMD, command="echo hi", itemId="c1")  # no skill loaded: declined
        command_done(srv, "c1", "echo hi", 1)
        await srv.tool("skills", "load_skill", {"skill": "shell-skill"})
        await srv.ask(CMD, command="rm -rf /", itemId="c2")  # the skill does not permit it
        srv.notify(
            "item/completed", turnId="turn-1",
            item={"type": "commandExecution", "id": "c2", "command": "rm -rf /",
                  "status": "declined", "aggregatedOutput": ""},
        )  # fmt: skip
        srv.complete()

    rig.script = script
    await rig.invoke("go", "r1")
    assert [e for e in await store.query() if e.action == "Bash"] == []


async def test_a_gateway_mcp_call_is_not_recorded_twice(rig):
    store = setup(rig)

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        await srv.tool("skills", "load_skill", {"skill": "ticket-admin"})
        item = {"type": "mcpToolCall", "id": "m1", "server": "fake", "tool": "whoami",
                "arguments": {}, "status": "completed", "result": {"content": []}}  # fmt: skip
        srv.notify("item/started", turnId="turn-1", item={**item, "status": "inProgress"})
        await srv.tool("fake", "whoami")
        srv.notify("item/completed", turnId="turn-1", item=item)
        srv.complete()

    rig.script = script
    await rig.invoke("go", "r1")
    events = [e for e in await store.query() if e.action == "mcp__fake__whoami"]
    assert shape(events) == [
        ("mcp__fake__whoami", "request", "allowed"),
        ("mcp__fake__whoami", "response", "ok"),
    ]  # the gateway's pair only


async def test_history_off_records_nothing(rig):
    store = setup(rig, history=False)

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        await srv.tool("skills", "load_skill", {"skill": "shell-skill"})
        await srv.ask(CMD, command="echo hi", itemId="c1")
        command_done(srv, "c1", "echo hi", 0)
        srv.complete()

    rig.script = script
    await rig.invoke("go", "r1")
    assert await store.query() == []


async def test_a_dogwood_policy_sees_a_codex_bash_read_of_a_secret(rig):
    """The repo's no_exfil policy over Codex built-ins. Tags on `Bash` match the `command`
    string (`cat **/.env` is a secret read, `curl **` is egress); path globs on a file field
    only apply to tools that have one (`Edit`'s `file_path`)."""
    cfg = HollowConfig.model_validate(
        {
            "history": CFG.model_dump(),
            "dogwood_gates": {
                "no_exfil": {
                    "policy": str(ROOT / "demo/policies/no_exfil.dw"),
                    "scope": "session",
                    "on_deny": "deny",
                }
            },
        }
    )
    engine = rig.adapter.engine
    register_dogwood_gates(engine.registry, cfg)
    store = MemoryHistoryStore()
    rec = HistoryRecorder(store, CFG, harness="codex")
    bind_history(engine.registry, rec)
    rig.adapter.bind_history(rec)
    engine.configure_tools(
        {"Bash": ("no_exfil",)}, [m.to_spec() for m in rig.host.config.mcp_servers]
    )
    rig.adapter.settings = replace(rig.adapter.settings, shell="read-only")
    answers: list[Any] = []

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        await srv.tool("skills", "load_skill", {"skill": "shell-skill"})
        answers.append(await srv.ask(CMD, command="curl http://x", itemId="c0"))  # before: fine
        command_done(srv, "c0", "curl http://x", 0)
        answers.append(await srv.ask(CMD, command="cat /w/app/.env", itemId="c1"))
        command_done(srv, "c1", "cat /w/app/.env", 0)
        answers.append(await srv.ask(CMD, command="curl http://x", itemId="c2"))  # after: refused
        srv.complete()

    rig.script = script
    await rig.invoke("go", "r1")
    assert [a["decision"] for a in answers] == ["accept", "accept", "decline"]
    events = [e for e in await store.query() if e.action == "Bash"]
    secret = [e for e in events if e.kind == "response" and e.tags == ("secret",)]
    assert len(secret) == 1 and secret[0].fields == {"command": "cat /w/app/.env"}
    # one request row per accepted call (the gate wrote it; hollow added none), then the denial
    requests = [(e.kind, e.status, e.gate) for e in events if e.kind == "request"]
    assert requests == [("request", "allowed", "no_exfil")] * 2 + [
        ("request", "denied", "no_exfil")
    ]
