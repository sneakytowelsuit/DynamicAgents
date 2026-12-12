"""AuthZEN 1.0 HTTPS-JSON client (PEP side): Access Evaluation, Access Evaluations, and PDP
metadata discovery. Every failure raises `PdpError` / `TimeoutError` with fixed hollow wording;
what the PDP or the network said stays in the log."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

log = logging.getLogger(__name__)

EVALUATION_PATH = "/access/v1/evaluation"
EVALUATIONS_PATH = "/access/v1/evaluations"
WELL_KNOWN = "/.well-known/authzen-configuration"
MAX_RESPONSE_BYTES = 256 * 1024
METADATA_TTL_S = 300.0


class PdpError(RuntimeError):
    """The policy decision point could not give a usable answer. Fail closed."""


@dataclass
class PdpClient:
    """One configured PDP. `transport` is for tests (httpx.MockTransport)."""

    name: str
    url: str
    timeout_s: float = 2.0
    discovery: bool = False
    bearer_env: str | None = None
    transport: httpx.AsyncBaseTransport | None = None
    _meta: tuple[float, dict[str, Any]] | None = field(default=None, repr=False)

    # -- public API ---------------------------------------------------------------------

    async def evaluate(self, body: dict[str, Any], request_id: str | None = None) -> dict[str, Any]:
        """POST one Access Evaluation. Returns `{"decision": bool, "context": {...}}`."""
        url = await self._endpoint("access_evaluation_endpoint", EVALUATION_PATH)
        data = await self._post(url, body, request_id)
        return _decision(data)

    async def evaluate_many(
        self, body: dict[str, Any], entries: list[dict[str, Any]], request_id: str | None = None
    ) -> list[dict[str, Any]] | None:
        """POST an Access Evaluations request. None = this PDP has no such endpoint (the caller
        then sends the entries one by one, as COAZ-MCP allows)."""
        url = await self._endpoint("access_evaluations_endpoint", EVALUATIONS_PATH, optional=True)
        if url is None:
            return None
        try:
            data = await self._post(url, body, request_id, soft=True)
        except _NotSupported:
            return None
        items = data.get("evaluations")
        if not isinstance(items, list) or len(items) != len(entries):
            self._fail("evaluations response does not match the request")
        return [_decision(i) for i in items]

    # -- internals ----------------------------------------------------------------------

    def _fail(self, why: str, *, status: int | None = None) -> Any:
        log.error("pdp %s: %s%s", self.name, why, f" (HTTP {status})" if status else "")
        raise PdpError(f"policy server '{self.name}' did not give a usable answer")

    def _headers(self, request_id: str | None) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        if request_id:
            h["X-Request-ID"] = request_id
        if self.bearer_env:
            token = os.environ.get(self.bearer_env)
            if not token:
                self._fail(f"bearer token env var {self.bearer_env} is not set")
            h["Authorization"] = f"Bearer {token}"
        return h

    async def _request(
        self, method: str, url: str, body: dict[str, Any] | None, request_id: str | None
    ) -> httpx.Response:
        try:
            async with asyncio.timeout(self.timeout_s):
                async with httpx.AsyncClient(
                    transport=self.transport,
                    timeout=httpx.Timeout(self.timeout_s),
                    follow_redirects=False,  # a redirect must not carry our credentials away
                ) as http:
                    resp = await http.request(
                        method, url, json=body, headers=self._headers(request_id)
                    )
        except (TimeoutError, httpx.TimeoutException):
            log.error("pdp %s timed out after %ss", self.name, self.timeout_s)
            raise TimeoutError(f"policy server '{self.name}' timed out") from None
        except httpx.HTTPError as e:
            self._fail(f"transport error {type(e).__name__}")
        return resp

    async def _post(
        self, url: str, body: dict[str, Any], request_id: str | None, *, soft: bool = False
    ) -> dict[str, Any]:
        resp = await self._request("POST", url, body, request_id)
        if soft and resp.status_code in (404, 405, 501):  # the PDP lacks this optional API
            raise _NotSupported
        if resp.status_code != 200:
            self._fail("unexpected status", status=resp.status_code)
        echoed = resp.headers.get("X-Request-ID")
        if request_id and echoed is not None and echoed != request_id:
            self._fail("response carries a different X-Request-ID")
        return self._json(resp)

    def _json(self, resp: httpx.Response) -> dict[str, Any]:
        if len(resp.content) > MAX_RESPONSE_BYTES:
            self._fail("response too large")
        if "json" not in resp.headers.get("Content-Type", "").lower():
            self._fail("response is not JSON")
        try:
            data = resp.json()
        except ValueError:
            self._fail("response is not valid JSON")
        if not isinstance(data, dict):
            self._fail("response is not a JSON object")
        return data

    async def _endpoint(self, key: str, default_path: str, *, optional: bool = False) -> str | None:
        base = self.url.rstrip("/")
        if not self.discovery:
            return base + default_path
        meta = await self._metadata()
        url = meta.get(key)
        if url is None:
            if optional:
                return None  # absent parameter: the PDP does not offer that API
            return base + default_path
        if not isinstance(url, str) or not _same_origin(url, base):
            self._fail(f"metadata names an endpoint outside the configured origin ({key})")
        return url

    async def _metadata(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._meta is not None and now - self._meta[0] < METADATA_TTL_S:
            return self._meta[1]
        base = self.url.rstrip("/")
        resp = await self._request("GET", base + WELL_KNOWN, None, None)
        if resp.status_code != 200:
            self._fail("metadata request failed", status=resp.status_code)
        data = self._json(resp)
        # AuthZEN 1.0 "PDP Metadata Validation": the identifier must equal the one we derived
        # the well-known URL from, or the document must not be used (PDP mix-up).
        ident = data.get("policy_decision_point")
        if not isinstance(ident, str) or ident.rstrip("/") != base:
            self._fail("metadata policy_decision_point does not match the configured url")
        self._meta = (now, data)
        return data


class _NotSupported(Exception):
    pass


def _same_origin(a: str, b: str) -> bool:
    x, y = urlsplit(a), urlsplit(b)
    return (x.scheme, x.netloc.lower()) == (y.scheme, y.netloc.lower())


def _decision(data: dict[str, Any]) -> dict[str, Any]:
    d = data.get("decision")
    if not isinstance(d, bool):  # "true", 1, missing: not a Decision. Fail closed.
        log.error("pdp response has no boolean 'decision'")
        raise PdpError("policy server did not give a usable answer")
    ctx = data.get("context")
    return {"decision": d, "context": ctx if isinstance(ctx, dict) else {}}
