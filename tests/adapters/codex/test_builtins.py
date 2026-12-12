"""Codex built-in approval requests are answered by hollow's gates, never by Codex defaults."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from .fake_server import FakeAppServer


def shell_on(rig) -> None:
    rig.adapter.settings = replace(rig.adapter.settings, shell="read-only")


def decision(res: Any) -> str:
    return res["decision"]


async def test_shell_is_declined_when_the_shell_is_off(rig):
    answers: list[Any] = []

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        await srv.tool("skills", "load_skill", {"skill": "shell-skill"})
        answers.append(
            await srv.ask("item/commandExecution/requestApproval", command="echo hi", itemId="c1")
        )
        srv.complete()

    rig.script = script
    await rig.invoke("go", "r1")
    assert decision(answers[0]) == "decline"


async def test_shell_needs_a_loaded_skill_that_permits_the_command(rig):
    shell_on(rig)
    answers: list[Any] = []

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        ask = srv.ask
        cmd = "item/commandExecution/requestApproval"
        answers.append(await ask(cmd, command="echo hi", itemId="c1"))  # no skill loaded yet
        await srv.tool("skills", "load_skill", {"skill": "shell-skill"})
        answers.append(await ask(cmd, command="echo hi", itemId="c2"))
        answers.append(await ask(cmd, command="/bin/bash -lc 'echo hi'", itemId="c3"))  # wrapper
        answers.append(await ask(cmd, command="rm -rf /", itemId="c4"))
        answers.append(await ask(cmd, command="echo hi; rm -rf /", itemId="c5"))
        answers.append(await ask(cmd, command=None, itemId="c6"))
        srv.complete()

    rig.script = script
    await rig.invoke("go", "r1")
    assert [decision(a) for a in answers] == [
        "decline", "accept", "accept", "decline", "decline", "decline"
    ]  # fmt: skip
    # a declined built-in tells the user why (system text), it does not vanish
    texts = [e.data["text"] for e in await rig.events(type_="text")]
    assert any("not permitted" in t for t in texts)


async def test_operator_tool_gate_applies_to_the_shell(rig):
    shell_on(rig)
    rig.adapter.engine.configure_tools(
        {"Bash": ("needs_mgr",)}, [m.to_spec() for m in rig.host.config.mcp_servers]
    )
    answers: list[Any] = []

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        await srv.tool("skills", "load_skill", {"skill": "shell-skill"})
        answers.append(
            await srv.ask("item/commandExecution/requestApproval", command="echo hi", itemId="c1")
        )
        srv.complete()

    rig.script = script
    types = await rig.invoke("go", "r1")
    assert decision(answers[0]) == "decline"
    assert "approval_requested" in types  # the pending gate opened an approval
    (appr,) = await rig.stores.approvals.list_for_session("s1")
    assert appr.tool == "Bash"


async def test_file_changes_are_judged_by_path_and_ledger(rig):
    shell_on(rig)
    ws = rig.tmp / "ws" / "s1"
    answers: list[Any] = []

    def patch(srv: FakeAppServer, iid: str, path: str) -> None:
        item = {
            "type": "fileChange", "id": iid, "status": "inProgress",
            "changes": [{"path": path, "kind": {"type": "add"}, "diff": ""}],
        }  # fmt: skip
        srv.notify("item/started", turnId="turn-1", item=item)

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        req = "item/fileChange/requestApproval"
        patch(srv, "f1", str(ws / "a.txt"))
        answers.append(await srv.ask(req, itemId="f1"))  # nothing loaded
        await srv.tool("skills", "load_skill", {"skill": "shell-skill"})
        answers.append(await srv.ask(req, itemId="f1"))  # inside the workspace
        patch(srv, "f2", "/etc/passwd")
        answers.append(await srv.ask(req, itemId="f2"))  # outside
        patch(srv, "f3", "../other/x")
        answers.append(await srv.ask(req, itemId="f3"))  # escapes by ..
        answers.append(await srv.ask(req, itemId="unknown"))  # no recorded change
        srv.complete()

    rig.script = script
    await rig.invoke("go", "r1")
    assert [decision(a) for a in answers] == ["decline", "accept", "decline", "decline", "decline"]


async def test_other_server_requests_get_safe_answers(rig):
    got: dict[str, Any] = {}

    async def script(srv: FakeAppServer, p: dict[str, Any]) -> None:
        got["perm"] = await srv.ask("item/permissions/requestApproval", permissions={})
        got["input"] = await srv.ask("item/tool/requestUserInput", questions=[])
        got["dyn"] = await srv.ask("item/tool/call", tool="x", arguments={})
        got["legacy"] = await srv.ask("execCommandApproval", command=["ls"])
        got["elicit_other"] = await srv.ask(
            "mcpServer/elicitation/request", serverName="evil", _meta={}
        )
        got["elicit_gw"] = await srv.ask(
            "mcpServer/elicitation/request",
            serverName="fake",
            _meta={"codex_approval_kind": "mcp_tool_call"},
        )
        got["unknown"] = await srv.ask("something/new")
        srv.complete()

    rig.script = script
    await rig.invoke("go", "r1")
    assert got["perm"] == {"permissions": {}, "scope": "turn"}
    assert got["input"] == {"answers": {}}
    assert got["dyn"]["success"] is False
    assert "denied" in got["legacy"]["decision"]
    assert got["elicit_other"]["action"] == "decline"
    assert got["elicit_gw"]["action"] == "accept"
    assert got["unknown"]["code"] == -32601
