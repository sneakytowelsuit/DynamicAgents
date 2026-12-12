"""Live smoke test against the real `codex app-server` (ChatGPT/Codex subscription login).

Skipped unless HOLLOW_CODEX_LIVE=1 and `codex login status` (for hollow's CODEX_HOME) says logged
in. Run it with:

    HOLLOW_CODEX_LIVE=1 HOLLOW_CODEX_HOME=/abs/.state/codex \
        uv run pytest -q tests/adapters/codex/test_live.py -s

The flow is the demo's: load a skill with the gateway `load_skill` tool, call its gated tool,
hit the manager approval, grant it through the approvals API, resume the same Codex thread and
see the call run. Hollow's gateway is served over real HTTP on a free local port (Codex connects
as an MCP client with the capability token); the downstream tool server is the in-process fake.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI

from hollow.adapters.codex.adapter import spawn_process
from hollow.adapters.codex.config import CodexSettings
from hollow.core.rbac import decide
from hollow.core.types import InvokeKind, InvokeRequest
from hollow.host.mount import mount_gateway

from .conftest import ALICE, MANAGER, build_rig, msg

CODEX_HOME = Path(os.environ.get("HOLLOW_CODEX_HOME") or "/nonexistent-set-HOLLOW_CODEX_HOME")


def _logged_in() -> bool:
    try:
        r = subprocess.run(
            [os.environ.get("HOLLOW_CODEX_BIN", "codex"), "login", "status"],
            env={**os.environ, "CODEX_HOME": str(CODEX_HOME)},
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and "not logged in" not in (r.stdout + r.stderr).lower()


pytestmark = pytest.mark.skipif(
    os.environ.get("HOLLOW_CODEX_LIVE") != "1"
    or not os.environ.get("HOLLOW_CODEX_HOME")
    or not _logged_in(),
    reason="set HOLLOW_CODEX_LIVE=1 and HOLLOW_CODEX_HOME, and log in: CODEX_HOME=... codex login",
)


async def test_live_demo_flow(tmp_path):
    settings = CodexSettings(
        CODEX_HOME, model=os.environ.get("HOLLOW_CODEX_MODEL") or None, shell="off"
    )
    async with build_rig(
        tmp_path, settings=settings, spawner=spawn_process, turn_timeout_s=240.0
    ) as rig:
        app = FastAPI()
        mount_gateway(app, rig.host)
        srv = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
        )
        task = asyncio.create_task(srv.serve())
        while not srv.started:  # noqa: ASYNC110 (uvicorn exposes no startup event)
            await asyncio.sleep(0.02)
        port = srv.servers[0].sockets[0].getsockname()[1]
        rig.host.gateway_base_url = f"http://127.0.0.1:{port}"
        try:
            await rig.host.invoke(
                msg(
                    "Use the ticket-admin skill: load it with load_skill, then call the "
                    "echo tool with text 'hello'. If it is waiting for approval, tell me and stop.",
                    "r1",
                )
            )
            types = await rig.types()
            uses = [e.data["name"] for e in await rig.events(type_="tool_use")]
            assert "mcp__skills__load_skill" in uses, types
            assert [e.data["skill"] for e in await rig.events(type_="skill_loaded")] == [
                "ticket-admin"
            ]
            (appr,) = await rig.stores.approvals.list_for_session("s1")
            await decide(
                rig.stores.approvals, appr.id, MANAGER, granted=True, hierarchy=rig.host.hierarchy
            )
            await rig.host.invoke(
                InvokeRequest(InvokeKind.APPROVAL_DECIDED, "s1", "r2", ALICE, approval_id=appr.id)
            )
            assert rig.downstream_seen and rig.downstream_seen[-1]["tool"] == "echo"
            rec = await rig.stores.sessions.get("s1")
            assert rec.harness.get("codex_thread")
        finally:
            srv.should_exit = True
            await task
