from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from gateway.conftest import build_downstream, mcp_client

from hollow.adapters.codex import CodexAdapter
from hollow.adapters.codex.config import CodexSettings
from hollow.core.config import HollowConfig, McpServerConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import ApproverPolicy, IdentityMode, InvokeKind, InvokeRequest, Principal
from hollow.gateway.downstream import auth_headers
from hollow.host import AgentHost
from hollow.identity import StaticCredentialBroker
from hollow.sources import LocalSkillSource
from hollow.store import open_stores

from .fake_server import FakeAppServer

ALICE = Principal("alice", roles=frozenset({"user"}))
MANAGER = Principal("mona", roles=frozenset({"manager"}))

SKILL = """---
name: ticket-admin
description: Close stale tickets.
allowed-tools: mcp__fake__echo mcp__fake__whoami
metadata:
  hollow-mcp: "fake"
---
# Ticket admin
Use echo.
"""


def msg(prompt: str, rid: str, sid: str = "s1") -> InvokeRequest:
    return InvokeRequest(InvokeKind.MESSAGE, sid, rid, ALICE, prompt=prompt)


class Rig:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.script: Any = None
        self.servers: list[FakeAppServer] = []
        self.server_kw: dict[str, Any] = {}
        self.spawned: list[tuple[list[str], dict[str, str]]] = []

    async def spawner(self, argv, env, cwd):  # type: ignore[no-untyped-def]
        self.spawned.append((list(argv), dict(env)))
        srv = FakeAppServer(
            self.script, gateway=self.host.gateway, env=env, argv=list(argv), **self.server_kw
        )
        self.servers.append(srv)
        return srv

    async def invoke(self, prompt: str, rid: str, sid: str = "s1") -> list[str]:
        await self.host.invoke(msg(prompt, rid, sid))
        return await self.types(sid)

    async def types(self, sid: str = "s1") -> list[str]:
        return [s.event.type for s in await self.stores.events.since(sid)]

    async def events(self, sid: str = "s1", type_: str | None = None):  # type: ignore[no-untyped-def]
        evs = [s.event for s in await self.stores.events.since(sid)]
        return [e for e in evs if type_ is None or e.type == type_]


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    r = Rig(tmp_path)
    skills = tmp_path / "skills" / "ticket-admin"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text(SKILL)
    registry = GateRegistry()
    registry.gate(
        "needs_mgr",
        on_deny="ask",
        message="manager sign-off needed",
        scope="call",
        approvers=ApproverPolicy(min_level="manager"),
    )(lambda ctx: False)
    r.stores = await open_stores(None)  # type: ignore[attr-defined]
    config = HollowConfig(
        workspace_root=tmp_path / "ws",
        mcp_servers=[
            McpServerConfig(
                name="fake",
                url="http://down/mcp",
                audience="fake-aud",
                identity=IdentityMode.AGENT,
                tool_gates={"echo": ["needs_mgr"]},
            )
        ],
    )
    engine = GateEngine(
        registry,
        r.stores.approvals,
        default_approvers=config.rbac.default_approvers.to_policy(),
    )
    adapter = CodexAdapter(
        engine,
        settings=CodexSettings(tmp_path / "codex-home"),
        spawner=r.spawner,
        turn_timeout_s=8.0,
    )
    down_app, seen = build_downstream()
    r.downstream_seen = seen  # type: ignore[attr-defined]
    ready, stop = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with down_app.router.lifespan_context(down_app):
            ready.set()
            await stop.wait()

    holder = asyncio.create_task(hold())
    await ready.wait()

    @asynccontextmanager
    async def connector(spec, cred):  # type: ignore[no-untyped-def]
        async with mcp_client(down_app, "/mcp", auth_headers(cred)) as c:
            yield c

    r.host = AgentHost(  # type: ignore[attr-defined]
        config,
        r.stores,
        engine,
        None,
        adapter,
        sources=[LocalSkillSource(tmp_path / "skills")],
        broker=StaticCredentialBroker(),
        gateway_base_url="http://gw.test",
        gateway_connector=connector,
    )
    r.adapter = adapter  # type: ignore[attr-defined]
    yield r
    await r.host.aclose()
    stop.set()
    await holder
    await r.stores.aclose()
