from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from hollow.core.types import InvokeKind, InvokeRequest, Principal
from hollow.host.clients import SESSION_HEADER, SIG_HEADER, TS_HEADER, sign
from hollow.host.http import create_runtime_app
from hollow.host.wire import request_to_json
from hollow.store import open_stores

from .conftest import Env


@pytest.fixture
async def env(tmp_path):
    """Memory only: TestClient runs the app on its own loop, which asyncpg pools can't cross."""
    stores = await open_stores(None)
    yield Env(tmp_path, stores)
    await stores.aclose()


SECRET = "s3cret"
ALICE = Principal("alice", name="Alice", roles=frozenset({"user"}))


def signed(body: dict, secret=SECRET, ts=None, extra=None):
    raw = json.dumps(body).encode()
    ts = str(ts if ts is not None else int(time.time()))
    h = {TS_HEADER: ts, SIG_HEADER: sign(secret, ts, raw), "Content-Type": "application/json"}
    h.update(extra or {})
    return raw, h


def body(sid=None, rid="r1", prompt="hello"):
    d = request_to_json(InvokeRequest(InvokeKind.MESSAGE, sid or "x", rid, ALICE, prompt=prompt))
    if sid is None:
        del d["session_id"]
    return d


def test_ping_and_auth(env):
    host, _ = env.host()
    c = TestClient(create_runtime_app(host, SECRET))
    assert c.get("/ping").json()["status"] == "Healthy"
    raw, h = signed(body("s1"))
    assert c.post("/invocations", content=raw).status_code == 401
    assert (
        c.post("/invocations", content=raw, headers={**h, SIG_HEADER: "v1=00"}).status_code == 401
    )
    raw2, h2 = signed(body("s1"), secret="wrong")
    assert c.post("/invocations", content=raw2, headers=h2).status_code == 401
    raw3, h3 = signed(body("s1"), ts=int(time.time()) - 3600)  # replay window
    assert c.post("/invocations", content=raw3, headers=h3).status_code == 401
    r = c.post("/invocations", content=raw, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "accepted"


async def test_session_id_from_header_and_conflicts(env):
    host, adapter = env.host()
    c = TestClient(create_runtime_app(host, SECRET))
    raw, h = signed(body(None), extra={SESSION_HEADER: "from-header"})
    assert c.post("/invocations", content=raw, headers=h).status_code == 200
    assert (await env.stores.sessions.get("from-header")).owner.subject == "alice"
    raw, h = signed(body("a"), extra={SESSION_HEADER: "b"})
    assert c.post("/invocations", content=raw, headers=h).status_code == 400
    raw, h = signed(body(None))  # no session anywhere
    assert c.post("/invocations", content=raw, headers=h).status_code == 400
    # another principal -> 403
    eve = InvokeRequest(InvokeKind.MESSAGE, "from-header", "r9", Principal("eve"), prompt="x")
    other = request_to_json(eve)
    raw, h = signed(other)
    assert c.post("/invocations", content=raw, headers=h).status_code == 403


def test_busy_is_409_and_sse_mode(env):
    import asyncio

    host, adapter = env.host()
    app = create_runtime_app(host, SECRET)
    with TestClient(app) as c:
        raw, h = signed(body("s1", "r1", "slow"))
        assert c.post("/invocations", content=raw, headers=h).status_code == 200
        assert c.get("/ping").json()["status"] == "HealthyBusy"
        raw, h = signed(body("s1", "r2", "again"))
        r = c.post("/invocations", content=raw, headers=h)
        assert r.status_code == 409 and r.headers["x-amzn-ErrorType"] == "Busy"
        assert r.headers["content-type"].startswith("application/problem+json")
        assert r.json()["type"].endswith("session-busy") and r.json()["retryable"] is True
        assert r.headers["retry-after"] == str(r.json()["retry_after_s"])
        c.portal.call(asyncio.sleep, 0)  # same loop as the app
        c.portal.call(lambda: adapter.release.set())
        time.sleep(0.2)
        raw, h = signed(body("s2", "r3", "stream me"), extra={"Accept": "text/event-stream"})
        r = c.post("/invocations", content=raw, headers=h)
        assert r.status_code == 200 and "event: done" in r.text


async def test_http_client_signs_retries_and_maps_busy(env):
    import httpx

    from hollow.host import Busy, HttpRuntimeClient

    calls: list[httpx.Request] = []
    script = [503, 200]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(script.pop(0), json={"status": "accepted"})

    client = HttpRuntimeClient(
        "http://rt",
        SECRET,
        backoff_s=0.001,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    req = InvokeRequest(InvokeKind.MESSAGE, "s9", "r1", ALICE, prompt="hi", user_token="t")
    await client.invoke(req)
    assert len(calls) == 2  # retried the 503
    r = calls[-1]
    assert r.url.path == "/invocations" and r.headers[SESSION_HEADER] == "s9"
    assert r.headers[SIG_HEADER] == sign(SECRET, r.headers[TS_HEADER], r.content)
    assert json.loads(r.content)["user_token"] == "t"

    busy = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(409)))
    with pytest.raises(Busy):
        await HttpRuntimeClient("http://rt", SECRET, client=busy).invoke(req)
    bad = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    with pytest.raises(RuntimeError, match="403"):
        await HttpRuntimeClient("http://rt", SECRET, client=bad).invoke(req)


def test_runtime_errors_are_problem_json(env):
    host, _ = env.host()
    c = TestClient(create_runtime_app(host, SECRET))
    pj = "application/problem+json"
    r = c.post("/invocations", content=b"{}")
    assert r.status_code == 401 and r.headers["content-type"].startswith(pj)
    assert r.json()["type"].endswith("unauthorized")
    assert r.json()["instance"].startswith("urn:uuid:")
    raw, h = signed(body(None))  # no session id anywhere
    r = c.post("/invocations", content=raw, headers=h)
    assert r.status_code == 400 and r.headers["content-type"].startswith(pj)
    assert r.json()["type"].endswith("bad-request") and "session id" in r.json()["detail"]
    raw = b"not json"
    ts = str(int(time.time()))
    h = {TS_HEADER: ts, SIG_HEADER: sign(SECRET, ts, raw)}
    r = c.post("/invocations", content=raw, headers=h)
    assert r.status_code == 400 and r.json()["detail"].startswith("invalid JSON")
    c.post("/invocations", content=signed(body("s9"))[0], headers=signed(body("s9"))[1])
    eve = InvokeRequest(InvokeKind.MESSAGE, "s9", "r9", Principal("eve"), prompt="x")
    raw, h = signed(request_to_json(eve))
    r = c.post("/invocations", content=raw, headers=h)
    assert r.status_code == 403 and r.headers["content-type"].startswith(pj)
    assert r.headers["x-amzn-ErrorType"] == "NotOwner" and r.json()["type"].endswith("forbidden")
