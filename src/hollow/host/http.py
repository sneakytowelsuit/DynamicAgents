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

import hmac
import json
import logging
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from hollow.host.clients import ALT_SESSION_HEADER, SESSION_HEADER, SIG_HEADER, TS_HEADER, sign
from hollow.host.errors import HostError
from hollow.host.host import AgentHost
from hollow.host.wire import request_from_json

log = logging.getLogger(__name__)
MAX_SKEW_S = 300


def create_runtime_app(host: AgentHost, secret: str | None) -> FastAPI:
    """`secret=None` disables auth (tests / local only)."""
    app = FastAPI(title="hollow-runtime")
    state = {"status": "Healthy", "changed": int(time.time())}

    @app.get("/ping")
    async def ping() -> dict[str, Any]:
        status = "HealthyBusy" if host.busy else "Healthy"
        if status != state["status"]:
            state["status"], state["changed"] = status, int(time.time())
        return {"status": status, "time_of_last_update": state["changed"]}

    @app.post("/invocations", response_model=None)
    async def invocations(request: Request) -> Any:
        raw = await request.body()
        if secret is not None:
            ts = request.headers.get(TS_HEADER, "")
            sig = request.headers.get(SIG_HEADER, "")
            try:
                fresh = abs(time.time() - int(ts)) <= MAX_SKEW_S
            except ValueError:
                fresh = False
            if not (fresh and hmac.compare_digest(sig, sign(secret, ts, raw))):
                raise HTTPException(401, "bad or missing signature")
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("body must be an object")
        except ValueError as e:
            raise HTTPException(400, f"invalid JSON: {e}") from None
        header_sid = request.headers.get(SESSION_HEADER) or request.headers.get(ALT_SESSION_HEADER)
        try:
            req = request_from_json(body, session_id=header_sid)
            if "text/event-stream" in request.headers.get("accept", ""):
                turn_stream = host.invoke_stream(req)
                first = await anext(turn_stream, None)  # checks + lease run before streaming
                return StreamingResponse(_sse(first, turn_stream), media_type="text/event-stream")
            await host.submit(req)
        except HostError as e:
            return JSONResponse(
                {"detail": str(e)},
                status_code=e.http_status,
                headers={"x-amzn-ErrorType": type(e).__name__},
            )
        return {"status": "accepted", "session_id": req.session_id, "request_id": req.request_id}

    return app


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
    return create_runtime_app(host, secret)


def main() -> None:
    import asyncio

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
