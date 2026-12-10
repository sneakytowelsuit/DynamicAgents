"""Downstream MCP access: a client with the credential's headers, and a per-server tool catalog."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import mcp_types as types
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from hollow.core.types import Credential, McpServerSpec

#: connector(spec, credential) -> async context manager yielding a connected mcp Client.
#: Tests inject one that talks to an in-process ASGI app.
Connector = Callable[[McpServerSpec, Credential], AbstractAsyncContextManager[Client]]

MAX_PAGES = 20


def auth_headers(cred: Credential) -> dict[str, str]:
    return {"Authorization": f"Bearer {cred.token}", **dict(cred.headers)}


@asynccontextmanager
async def http_connector(spec: McpServerSpec, cred: Credential):  # type: ignore[no-untyped-def]
    """Streamable HTTP to `spec.url`; `Authorization: Bearer <token>` plus credential headers
    on every request. One short-lived connection per call (the downstream is stateless)."""
    http = create_mcp_http_client(headers=auth_headers(cred))
    async with http:
        transport = streamable_http_client(spec.url, http_client=http, terminate_on_close=False)
        async with Client(transport, cache=None) as client:
            yield client


async def list_all(client: Client) -> list[types.Tool]:
    tools: list[types.Tool] = []
    cursor: str | None = None
    for _ in range(MAX_PAGES):
        res = await client.list_tools(cursor=cursor)
        tools += list(res.tools)
        cursor = res.next_cursor
        if not cursor:
            break
    return tools


@dataclass
class _Entry:
    tools: list[types.Tool]
    fetched_at: float


@dataclass
class ToolCatalog:
    """Downstream tool lists, one per server, shared across sessions, refreshed after `ttl_s`.

    Fetched with an AGENT-mode credential (never a user's): a tool catalog is server-wide, not
    per user, and listing must not need a signed-in user (the harness lists tools when it
    connects, possibly in a turn started by an approver). A failed refresh serves the stale
    entry when there is one."""

    ttl_s: float = 300.0
    clock: Callable[[], float] = time.monotonic
    _entries: dict[str, _Entry] = field(default_factory=dict)

    def cached(self, server: str) -> _Entry | None:
        return self._entries.get(server)

    def fresh(self, server: str) -> list[types.Tool] | None:
        e = self._entries.get(server)
        if e and self.clock() - e.fetched_at < self.ttl_s:
            return e.tools
        return None

    def put(self, server: str, tools: list[types.Tool]) -> None:
        self._entries[server] = _Entry(tools, self.clock())

    def invalidate(self, server: str | None = None) -> None:
        if server is None:
            self._entries.clear()
        else:
            self._entries.pop(server, None)

    async def get(
        self, server: str, fetch: Callable[[], Awaitable[list[types.Tool]]]
    ) -> list[types.Tool]:
        hit = self.fresh(server)
        if hit is not None:
            return hit
        try:
            tools = await fetch()
        except Exception:
            stale = self._entries.get(server)
            if stale is not None:
                return stale.tools
            raise
        self.put(server, tools)
        return tools


def tool_dict(t: types.Tool) -> dict[str, Any]:
    return t.model_dump(by_alias=True, exclude_none=True)
