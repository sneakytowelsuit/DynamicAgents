"""Mount the MCP gateway and the actor-attestation JWKS on a FastAPI/Starlette app.

    from hollow.host.mount import mount_gateway
    mount_gateway(app, host)          # /mcp/<server> and /.well-known/hollow-jwks.json

The runtime service (`hollow.host.http`) does this itself. The control plane must do it too when
it hosts the runtime in-process (LocalRuntimeClient), because the harness then calls back into
the control plane's port. Both mounts are plain ASGI apps; the gateway starts its MCP session
manager lazily on the first request, so no lifespan wiring is needed (`host.aclose()` stops it).
"""

from __future__ import annotations

from typing import Any

from hollow.host.host import AgentHost


def mount_gateway(app: Any, host: AgentHost) -> None:
    app.mount("/mcp", host.gateway.asgi, name="hollow-gateway")
    if host.signer is not None:
        from hollow.identity import jwks_app

        app.mount("/.well-known", jwks_app(host.signer), name="hollow-jwks")
