"""RuntimeClient implementations: in-process and REST (with HMAC auth)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from typing import Any

import httpx

from hollow.core.types import InvokeRequest
from hollow.host.errors import Busy
from hollow.host.host import AgentHost
from hollow.host.wire import request_to_json

log = logging.getLogger(__name__)
SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
ALT_SESSION_HEADER = "X-Hollow-Session-Id"
TS_HEADER = "X-Hollow-Timestamp"
SIG_HEADER = "X-Hollow-Signature"


def sign(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return "v1=" + mac.hexdigest()


class LocalRuntimeClient:
    """In-process: the turn runs as a background task of this process. Busy raises here."""

    def __init__(self, host: AgentHost):
        self.host = host

    async def invoke(self, request: InvokeRequest) -> None:
        await self.host.submit(request)

    async def health(self) -> dict[str, Any]:
        return await self.host.health()


class HttpRuntimeClient:
    """POST {base_url}/invocations, signed with HMAC(secret, timestamp.body). Retries
    connection errors, 429 and 5xx with backoff; 409 raises Busy (not retried here: callers
    decide; the outbox worker backs off)."""

    def __init__(
        self,
        base_url: str,
        secret: str,
        *,
        retries: int = 3,
        backoff_s: float = 0.5,
        timeout_s: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.secret = secret
        self.retries = retries
        self.backoff_s = backoff_s
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def invoke(self, request: InvokeRequest) -> None:
        import json

        body = json.dumps(request_to_json(request)).encode()
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            ts = str(int(time.time()))
            headers = {
                "Content-Type": "application/json",
                SESSION_HEADER: request.session_id,
                TS_HEADER: ts,
                SIG_HEADER: sign(self.secret, ts, body),
            }
            try:
                r = await self._client.post(
                    f"{self.base_url}/invocations", content=body, headers=headers
                )
            except httpx.TransportError as e:
                last = e
            else:
                if r.status_code == 409:
                    raise Busy(r.text)
                if r.status_code == 429 or r.status_code >= 500:
                    last = RuntimeError(f"runtime returned {r.status_code}: {r.text[:200]}")
                elif r.status_code >= 400:
                    raise RuntimeError(f"runtime rejected the request ({r.status_code}): {r.text}")
                else:
                    return
            if attempt < self.retries:
                await asyncio.sleep(self.backoff_s * 2**attempt)
        raise RuntimeError(f"runtime unreachable after {self.retries + 1} attempts: {last}")

    async def health(self) -> dict[str, Any]:
        """GET {base_url}/health (signed). Never raises: an unreachable runtime is reported."""
        ts = str(int(time.time()))
        headers = {TS_HEADER: ts, SIG_HEADER: sign(self.secret, ts, b"")}
        try:
            r = await self._client.get(f"{self.base_url}/health", headers=headers, timeout=5.0)
            if r.status_code != 200:
                return {"status": "degraded", "reason": f"runtime /health returned {r.status_code}"}
            data = r.json()
            return data if isinstance(data, dict) else {"status": "degraded", "reason": "bad body"}
        except Exception as e:
            return {"status": "degraded", "reason": f"runtime unreachable: {type(e).__name__}: {e}"}
