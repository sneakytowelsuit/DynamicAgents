"""The tickets MCP server (official `mcp` SDK 2.x, `MCPServer`, streamable HTTP at /mcp).

Run:  python -m hollow_demo.tickets     (env: see `main`)
Every tool result carries an `attribution` block: exactly what this server saw about the caller.
"""

from __future__ import annotations

import os
from typing import Any

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from hollow_demo.tickets.auth import AuthError, Identity, Settings, Verifier
from hollow_demo.tickets.db import TicketDB

AGENT_ONLY = "close_stale_tickets"


def _deny(status: int, msg: str) -> JSONResponse:
    return JSONResponse(
        {"error": msg},
        status_code=status,
        headers={"WWW-Authenticate": f'Bearer error="invalid_token", error_description="{msg}"'},
    )


class _McpAuth:
    """ASGI guard: /mcp requires a valid bearer (401 otherwise). Tools re-resolve the identity
    from the same headers, so what they attribute is what was verified."""

    def __init__(self, app: ASGIApp, verifier: Verifier, path: str = "/mcp"):
        self.app, self.verifier, self.path = app, verifier, path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].rstrip("/") == self.path:
            req = Request(scope)
            try:
                await self.verifier.identity(req.headers)
            except AuthError as e:
                await _deny(401, str(e))(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_server(
    settings: Settings | None = None,
    db: TicketDB | None = None,
    verifier: Verifier | None = None,
    *,
    records_public: bool = False,
) -> tuple[MCPServer, Verifier, TicketDB]:
    settings = settings or Settings.from_env()
    verifier = verifier or Verifier(settings)
    db = db or TicketDB(os.environ.get("TICKETS_DB", ".state/tickets.db"))
    mcp = MCPServer(
        "tickets",
        instructions="Demo ticket desk. Every result includes an `attribution` block.",
    )

    async def who(ctx: Context) -> Identity:
        try:
            return await verifier.identity(ctx.headers or {})
        except AuthError as e:
            raise ToolError(f"unauthenticated: {e}") from None

    def attribution(i: Identity) -> dict[str, Any]:
        return i.as_dict()

    @mcp.tool()
    async def whoami(ctx: Context) -> dict[str, Any]:
        """Echo the identity this server sees: sub, preferred_username, azp, act, aud."""
        i = await who(ctx)
        return {
            "sub": i.sub,
            "preferred_username": i.preferred_username,
            "azp": i.azp,
            "act": i.act,
            "aud": list(i.aud),
            "attribution": attribution(i),
        }

    @mcp.tool()
    async def list_my_tickets(ctx: Context) -> dict[str, Any]:
        """List tickets owned by the caller (owner == sub)."""
        i = await who(ctx)
        return {"tickets": db.list_for_owner(i.sub), "attribution": attribution(i)}

    @mcp.tool()
    async def create_ticket(title: str, body: str, ctx: Context) -> dict[str, Any]:
        """Create a ticket owned by the caller; records the acting agent and any approvals."""
        i = await who(ctx)
        t = db.create(
            title=title,
            body=body,
            owner=i.sub,
            created_by=i.sub,
            created_via=i.actor,
            approvals=list(i.approvals),
        )
        return {"ticket": t, "attribution": attribution(i)}

    @mcp.tool(name=AGENT_ONLY)
    async def close_stale_tickets(older_than_days: float, ctx: Context) -> dict[str, Any]:
        """Close every open ticket older than N days. Only the hollow agent identity may do this."""
        i = await who(ctx)
        if i.azp != settings.agent_client:
            raise ToolError(
                f"close_stale_tickets requires the agent identity ({settings.agent_client}); "
                f"token azp is {i.azp!r}"
            )
        ids = db.close_stale(older_than_days=older_than_days, closed_by=i.azp)
        return {"closed": ids, "closed_by": i.azp, "attribution": attribution(i)}

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    @mcp.custom_route("/records", methods=["GET"])
    async def records(request: Request) -> Response:
        """Read-only dump of every ticket with its provenance (for the E2E audit comparison)."""
        if not records_public:
            try:
                await verifier.identity(request.headers)
            except AuthError as e:
                return _deny(401, str(e))
        return JSONResponse({"tickets": db.all()})

    return mcp, verifier, db


def create_app(
    settings: Settings | None = None,
    db: TicketDB | None = None,
    verifier: Verifier | None = None,
    *,
    records_public: bool | None = None,
) -> ASGIApp:
    if records_public is None:
        records_public = os.environ.get("TICKETS_RECORDS_PUBLIC") == "1"
    mcp, verifier, _ = build_server(settings, db, verifier, records_public=records_public)
    inner = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        # Bearer-JWT auth is the control here; Host checks would only break container names.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return _McpAuth(inner, verifier)


def main() -> None:
    env = os.environ
    uvicorn.run(
        create_app(),
        host=env.get("TICKETS_HOST", "127.0.0.1"),
        port=int(env.get("TICKETS_PORT", "8300")),
        log_level=env.get("TICKETS_LOG_LEVEL", "info"),
    )


if __name__ == "__main__":
    main()
