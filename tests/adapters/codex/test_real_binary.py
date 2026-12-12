"""The real `codex app-server` binary against hollow's real gateway over HTTP, with no model and no
login: Codex's MCP client connects with the capability token from `bearer_token_env_var`, lists the
gateway's tools and calls them (`mcpServer/tool/call`). This checks the generated config, the
token plumbing and the wire names; the model-driven flow is in test_live.py."""

from __future__ import annotations

import asyncio
import json
import shutil
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI

from hollow.adapters.codex import protocol as proto
from hollow.adapters.codex.adapter import spawn_process
from hollow.adapters.codex.config import (
    CodexSettings,
    app_server_argv,
    app_server_env,
    write_config,
)
from hollow.host.mount import mount_gateway

from .conftest import build_rig

pytestmark = pytest.mark.skipif(shutil.which("codex") is None, reason="codex is not installed")


async def test_codex_connects_to_the_gateway_with_the_capability_token(tmp_path):
    settings = CodexSettings(tmp_path / "codex-home")
    async with build_rig(tmp_path, settings=settings, spawner=spawn_process) as rig:
        app = FastAPI()
        mount_gateway(app, rig.host)
        srv = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
        )
        task = asyncio.create_task(srv.serve())
        while not srv.started:  # noqa: ASYNC110 (uvicorn exposes no startup event)
            await asyncio.sleep(0.02)
        base = f"http://127.0.0.1:{srv.servers[0].sockets[0].getsockname()[1]}"
        peer = None
        try:
            rig.host.gateway_base_url = base
            await rig.invoke("create the session", "r0")  # not logged in: ends with an error
            token = rig.host.tokens.issue("s1", "r1", "alice")
            write_config(settings, base, ["fake", "skills"])
            ws = tmp_path / "ws" / "s1"
            ws.mkdir(parents=True, exist_ok=True)
            q: asyncio.Queue[Any] = asyncio.Queue()
            t = await spawn_process(app_server_argv(settings), app_server_env(settings, token), ws)
            peer = proto.AppServerPeer(t, lambda k, p: q.put_nowait((k, p)))
            peer.start()
            await peer.request(
                "initialize",
                {
                    "clientInfo": {"name": "hollow", "title": None, "version": "0"},
                    "capabilities": None,
                },
            )
            await peer.notify("initialized")
            skills = await peer.request("skills/list", {"cwds": [str(ws)], "forceReload": True})
            assert [s for e in skills["data"] for s in e["skills"]] == []  # no native skills
            th = await peer.request(
                "thread/start",
                {"cwd": str(ws), "approvalPolicy": "on-request", "sandbox": "read-only"},
            )
            tid = th["thread"]["id"]
            st = await peer.request(
                "mcpServerStatus/list", {"threadId": tid, "detail": "full"}, deadline_s=30
            )
            by_name = {s["name"]: s for s in st["data"]}
            assert set(by_name) >= {"fake", "skills"}, json.dumps(st)[:500]
            assert "load_skill" in by_name["skills"]["tools"], by_name["skills"]
            assert "echo" in by_name["fake"]["tools"]

            async def call(server: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
                return await peer.request(
                    "mcpServer/tool/call",
                    {"threadId": tid, "server": server, "tool": tool, "arguments": args},
                    deadline_s=30,
                )

            refused = await call("fake", "whoami", {})
            assert refused.get("isError") and "NOT LOADED" in json.dumps(refused["content"])
            loaded = await call("skills", "load_skill", {"skill": "ticket-admin"})
            assert not loaded.get("isError"), loaded
            ok = await call("fake", "whoami", {})
            assert not ok.get("isError"), ok
            assert [e.data["skill"] for e in await rig.events(type_="skill_loaded")] == [
                "ticket-admin"
            ]
        finally:
            if peer is not None:
                await peer.close()
            srv.should_exit = True
            await task
