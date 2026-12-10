"""REST face of the agent runtime, in the common agent-platform shape.

* `POST /invocations`: body = InvokeRequest JSON (see `hollow.host.wire`). The session id may
  come from the body or a header: `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id` (the AgentCore
  Runtime header, confirmed in AWS docs) or `X-Hollow-Session-Id`. Responds 200 JSON
  `{"status":"accepted"}` once the turn is accepted (lease held, request claimed) and runs it in
  the background; events flow through the shared EventLog. With `Accept: text/event-stream` the
  events are streamed as SSE instead. 409 = session busy (retryable), 403 = not the owner,
  404 = unknown session for a continuation, 400 = malformed, 401 = bad signature.
* `GET /ping`: `{"status": "Healthy" | "HealthyBusy", "time_of_last_update": <epoch s>}`, where
  HealthyBusy keeps an AgentCore session alive while background turns run (the timestamp only
  changes when the status does, per the AgentCore docs).
* AgentCore serves on port 8080 by default; `python -m hollow.host.http` does the same
  (HOLLOW_RUNTIME_PORT).

Auth between control plane and runtime: HMAC-SHA256 over `"<timestamp>.<body>"` with the shared
secret (`HOLLOW_RUNTIME_SECRET`), headers `X-Hollow-Timestamp` / `X-Hollow-Signature: v1=<hex>`,
±300 s skew window. /ping is open. On AgentCore itself, the platform's own authorizer
(SigV4/JWT) fronts the container; the HMAC still protects direct access. ASSUMPTION: the platform
forwards the control plane's body and the session header unchanged.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from hollow.core import problems as P
from hollow.host.clients import ALT_SESSION_HEADER, SESSION_HEADER, SIG_HEADER, TS_HEADER, sign
from hollow.host.errors import BadRequest
from hollow.host.host import AgentHost
from hollow.host.problem_http import ProblemError, install_problem_handlers
from hollow.host.wire import request_from_json

log = logging.getLogger(__name__)
MAX_SKEW_S = 300


def create_runtime_app(host: AgentHost, secret: str | None) -> FastAPI:
    """`secret=None` disables auth (tests / local only). Every error is
    `application/problem+json` (RFC 9457); HostErrors map via their `http_status`."""
    app = FastAPI(title="hollow-runtime")
    base_uri = getattr(getattr(host, "config", None), "problems", None)
    install_problem_handlers(app, base_uri.base_uri if base_uri else P.DEFAULT_BASE_URI)
    state = {"status": "Healthy", "changed": int(time.time())}

    @app.get("/ping")
    async def ping() -> dict[str, Any]:
        status = "HealthyBusy" if host.busy else "Healthy"
        if status != state["status"]:
            state["status"], state["changed"] = status, int(time.time())
        return {"status": status, "time_of_last_update": state["changed"]}

    def verify(request: Request, raw: bytes) -> None:
        if secret is not None:
            ts = request.headers.get(TS_HEADER, "")
            sig = request.headers.get(SIG_HEADER, "")
            try:
                fresh = abs(time.time() - int(ts)) <= MAX_SKEW_S
            except ValueError:
                fresh = False
            if not (fresh and hmac.compare_digest(sig, sign(secret, ts, raw))):
                raise ProblemError(P.unauthorized("bad or missing signature", base_uri=_base(app)))

    @app.get("/health")
    async def health(request: Request) -> dict[str, Any]:
        """Detailed health (router backends, with reasons). Signed like /invocations (empty
        body) because reasons are operational detail; /ping stays open for platform probes.
        Always HTTP 200: `degraded` means "serving through fallbacks", not "restart me"."""
        verify(request, b"")
        return await host.health()

    @app.post("/invocations", response_model=None)
    async def invocations(request: Request) -> Any:
        raw = await request.body()
        verify(request, raw)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("body must be an object")
        except ValueError as e:
            raise BadRequest(f"invalid JSON: {e}") from None
        header_sid = request.headers.get(SESSION_HEADER) or request.headers.get(ALT_SESSION_HEADER)
        req = request_from_json(body, session_id=header_sid)
        if "text/event-stream" in request.headers.get("accept", ""):
            turn_stream = host.invoke_stream(req)
            first = await anext(turn_stream, None)  # checks + lease run before streaming
            return StreamingResponse(_sse(first, turn_stream), media_type="text/event-stream")
        await host.submit(req)
        return {"status": "accepted", "session_id": req.session_id, "request_id": req.request_id}

    from hollow.host.mount import mount_gateway

    mount_gateway(app, host)  # /mcp/<server> (harness -> gateway) and /.well-known/hollow-jwks.json
    return app


def _base(app: FastAPI) -> str:
    return getattr(app.state, "problem_base_uri", None) or P.DEFAULT_BASE_URI


async def _sse(first: Any, rest: AsyncIterator[Any]) -> AsyncIterator[str]:
    def line(e: Any) -> str:
        data = {"type": e.type, "session_id": e.session_id, "request_id": e.request_id}
        body = json.dumps({**data, "data": dict(e.data)}, default=str)
        return f"event: {e.type}\ndata: {body}\n\n"

    if first is not None:
        yield line(first)
    async for e in rest:
        yield line(e)


def _config_path() -> Path:
    return Path(os.environ.get("HOLLOW_CONFIG", "hollow.yaml")).resolve()


async def _build() -> FastAPI:
    from hollow.host.factory import build_host
    from hollow.host.stores import open_stores

    cfg_path = _config_path()
    stores = await open_stores(os.environ.get("HOLLOW_DATABASE_URL"))
    host = build_host(cfg_path, stores)
    secret = os.environ.get("HOLLOW_RUNTIME_SECRET")
    if not secret:
        raise SystemExit("HOLLOW_RUNTIME_SECRET is required for the runtime service")
    app = create_runtime_app(host, secret)
    # key/binary checks + probes run in the background so a slow probe never delays serving
    app.state.router_checks = asyncio.create_task(host.start_router_checks())
    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO)

    # Build inside one loop so async store pools belong to it, then serve in the same loop.
    async def run() -> None:
        app = await _build()
        cfg = uvicorn.Config(
            app,
            host=os.environ.get("HOLLOW_RUNTIME_HOST", "0.0.0.0"),  # noqa: S104
            port=int(os.environ.get("HOLLOW_RUNTIME_PORT", "8080")),
        )
        await uvicorn.Server(cfg).serve()

    asyncio.run(run())


if __name__ == "__main__":
    main()
