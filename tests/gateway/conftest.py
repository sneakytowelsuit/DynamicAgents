"""Gateway test rig: a fake downstream MCP server (in-process ASGI, stateless streamable HTTP),
a fake warm session, and an MCP client that talks to the gateway through its ASGI app."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from hollow.adapters.claude_sdk.adapter import default_ledger as SessionLedger
from hollow.adapters.claude_sdk.profile import CLAUDE_PROFILE
from hollow.core.types import (
    Credential,
    IdentityMode,
    McpServerSpec,
    Principal,
    RequestContext,
    SkillManifest,
)
from hollow.gateway import CapabilityTokens, Gateway, SessionHandle, SessionRefused
from hollow.gateway.downstream import auth_headers
from hollow.gateway.problems import problem
from hollow.gateway.tokens import Capability
from hollow.identity import StaticCredentialBroker
from hollow.store.memory import MemoryAuditLog
from hollow.store.tasks import MemoryTaskStore

SECRET = "test-runtime-secret"


class AttestingBroker(StaticCredentialBroker):
    """Static tokens, plus an attestation header for agent_for_user (like the real broker)."""

    async def credential_for(self, *, server, tool, request):  # type: ignore[no-untyped-def]
        c = await super().credential_for(server=server, tool=tool, request=request)
        if c.mode is IdentityMode.AGENT_FOR_USER:
            c = dataclasses.replace(
                c,
                headers={"X-Hollow-Actor": f"att-for-{c.subject}-{request.extra['approval_ids']}"},
            )
        return c


@dataclass
class Downstream:
    app: Any
    seen: list[dict[str, Any]] = field(default_factory=list)  # headers + tool of each call


def build_downstream() -> tuple[Any, list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []
    mcp = MCPServer("fake")

    @mcp.tool()
    async def echo(text: str, ctx: Context) -> dict[str, Any]:
        """Echo."""
        seen.append({"tool": "echo", **{k.lower(): v for k, v in (ctx.headers or {}).items()}})
        return {"echo": text}

    @mcp.tool()
    async def whoami(ctx: Context) -> dict[str, Any]:
        """Who."""
        seen.append({"tool": "whoami", **{k.lower(): v for k, v in (ctx.headers or {}).items()}})
        return {"ok": True}

    @mcp.tool()
    async def hidden_tool() -> str:
        """No skill mentions this."""
        return "x"

    @mcp.tool()
    async def boom() -> str:
        """Fails."""
        raise ToolError("kaboom")

    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return app, seen


def asgi_client(app: Any, headers: dict[str, str]) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test", headers=headers
    )


@asynccontextmanager
async def mcp_client(
    app: Any, path: str, headers: dict[str, str], **client_kw: Any
) -> AsyncIterator[Client]:
    http = asgi_client(app, headers)
    async with http:
        t = streamable_http_client(f"http://test{path}", http_client=http, terminate_on_close=False)
        async with Client(t, cache=None, **client_kw) as c:
            yield c


@pytest.fixture
async def downstream() -> AsyncIterator[Downstream]:
    app, seen = build_downstream()
    ready, stop = asyncio.Event(), asyncio.Event()

    async def hold() -> None:  # lifespan scopes must be entered and exited by one task
        async with app.router.lifespan_context(app):
            ready.set()
            await stop.wait()

    task = asyncio.create_task(hold())
    await ready.wait()
    yield Downstream(app, seen)
    stop.set()
    await task


def skill(name: str, *allowed: str, mcp: str = "fake") -> SkillManifest:
    return SkillManifest(
        name, f"{name} skill", "test", allowed_tools=tuple(allowed), metadata={"hollow-mcp": mcp}
    )


@dataclass
class FakeSessions:
    """A SessionResolver serving one fixed session; `handle` None = no such session."""

    handle: SessionHandle | None
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    async def resolve(self, cap: Capability) -> SessionHandle:
        h = self.handle
        if h is None or h.session_id != cap.session_id or h.owner != cap.subject:
            raise SessionRefused(
                problem("session-unknown", "no such session", base_uri="urn:hollow:problem:")
            )
        return h


def make_handle(
    tmp_path: Path,
    sessions_events: list[tuple[str, dict[str, Any]]],
    *,
    session_id: str = "s1",
    user_token: str | None = "user-jwt",
    visible: list[SkillManifest] | None = None,
    loaded: list[SkillManifest] | None = None,
    approvals: Any = None,
) -> SessionHandle:
    ledger = SessionLedger(["Read"])
    for m in loaded or []:
        ledger.unlock(m)
    vis = {m.name: m for m in (visible or loaded or [])}
    ctx = RequestContext(
        session_id,
        "r1",
        Principal("bob", roles=frozenset({"senior"})),
        "hi",
        approvals=approvals,
        extra={"user_token": user_token},
    )
    ws = tmp_path / "ws"
    (ws / ".claude" / "skills").mkdir(parents=True, exist_ok=True)

    def emit(type_: str, **data: Any) -> None:
        sessions_events.append((type_, data))

    return SessionHandle(
        session_id, ctx, ledger, ws, ws / ".claude" / "skills", vis, emit, owner="bob",
        loaded={m.name for m in loaded or []},
    )  # fmt: skip


@dataclass
class Rig:
    gateway: Gateway
    audit: MemoryAuditLog
    sessions: FakeSessions
    tokens: CapabilityTokens
    downstream: Downstream
    broker: AttestingBroker
    waits: list[tuple[str, str, str]]

    def token(self, session_id: str = "s1", request_id: str = "r1") -> str:
        return self.tokens.issue(session_id, request_id, "bob")

    def client(self, path: str = "/mcp/fake", token: str | None = None, **client_kw: Any):  # type: ignore[no-untyped-def]
        """An MCP client. Default: auto-negotiated (2026-07-28 against this gateway); pass
        `mode="legacy"` for a 2025-11-25 handshake client, `extensions=[...]` for capabilities."""
        t = token if token is not None else self.token()
        return mcp_client(self.gateway.asgi, path, {"Authorization": f"Bearer {t}"}, **client_kw)


RigFactory = Callable[..., Rig]


@pytest.fixture
async def make_rig(downstream: Downstream, tmp_path: Path):  # type: ignore[no-untyped-def]
    gateways: list[Gateway] = []

    def build(
        *,
        identity: IdentityMode = IdentityMode.USER,
        tool_identity: dict[str, IdentityMode] | None = None,
        engine: Any = None,  # a GateEngine: enables TOOL-stage gating
        tool_gates: dict[str, tuple[str, ...]] | None = None,  # operator gates on server "fake"
        gateway_kw: dict[str, Any] | None = None,  # extra Gateway kwargs (sources, ledgers, ...)
        **handle_kw: Any,
    ) -> Rig:
        events: list[tuple[str, dict[str, Any]]] = []
        handle = make_handle(tmp_path, events, **handle_kw)
        sessions = FakeSessions(handle, events)
        spec = McpServerSpec(
            "fake",
            "http://down/mcp",
            identity,
            "fake-aud",
            tool_identity=tool_identity or {},
            tool_gates=tool_gates or {},
        )
        if engine is not None:
            engine.configure_tools(engine.tool_gates, [spec])
        audit = MemoryAuditLog()
        tokens = CapabilityTokens(SECRET)
        broker = AttestingBroker()
        waits: list[tuple[str, str, str]] = []

        @asynccontextmanager
        async def connector(spec: McpServerSpec, cred: Credential) -> AsyncIterator[Client]:
            async with mcp_client(downstream.app, "/mcp", auth_headers(cred)) as c:
                yield c

        gw = Gateway(
            [spec],
            broker,
            sessions,
            tokens,
            naming=CLAUDE_PROFILE.naming,
            audit=audit,
            connector=connector,
            on_wait_for_user=lambda s, srv, t, p: waits.append((s, srv, t)),
            engine=engine,
            **{"task_store": MemoryTaskStore(), "task_ttl_s": 3600.0, **(gateway_kw or {})},
        )
        gateways.append(gw)
        return Rig(gw, audit, sessions, tokens, downstream, broker, waits)

    yield build
    for g in gateways:
        await g.aclose()
