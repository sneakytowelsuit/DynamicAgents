"""Runtime /health, host.health(), RuntimeClient.health and the control plane /healthz."""

from __future__ import annotations

import time

import httpx
import pytest
from fastapi.testclient import TestClient

from hollow.core.config import HollowConfig
from hollow.host.clients import SIG_HEADER, TS_HEADER, HttpRuntimeClient, sign
from hollow.host.http import create_runtime_app
from hollow.router import JevRouter, LayeredRouter, LLMRouter
from hollow.router.llm import Classification
from hollow.server.app import create_app
from hollow.store import open_stores

from .conftest import Env

SECRET = "s3cret"


class Err401(Exception):
    status = 401


class FakeTypeSafe:
    async def system_one(self, state, questions, *, model=None):
        raise Err401("invalid api key")


class FakeClassifier:
    model = "fake"

    async def classify(self, prompt, skills):
        return Classification([], {})


@pytest.fixture
async def env(tmp_path):
    stores = await open_stores(None)
    yield Env(tmp_path, stores)
    await stores.aclose()


def _signed_get():
    ts = str(int(time.time()))
    return {TS_HEADER: ts, SIG_HEADER: sign(SECRET, ts, b"")}


def _degraded_router():
    jev = JevRouter(FakeTypeSafe())
    return LayeredRouter(jev=jev, llm=LLMRouter(FakeClassifier()))


async def test_host_health_no_router(env):
    host, _ = env.host()
    h = await host.health()
    assert h["status"] == "ok" and h["components"]["router"]["status"] == "disabled"


async def test_host_health_degraded_router(env):
    host, _ = env.host()
    host.runtime.router = _degraded_router()
    await host.start_router_checks()  # probe finds the bad key
    h = await host.health()
    assert h["status"] == "degraded"
    assert h["components"]["router"]["components"]["jev"]["status"] == "degraded"


async def test_runtime_health_endpoint_and_client(env):
    host, _ = env.host()
    host.runtime.router = _degraded_router()
    await host.start_router_checks()
    app = create_runtime_app(host, SECRET)
    c = TestClient(app)
    assert c.get("/ping").json()["status"] == "Healthy"  # shape unchanged
    assert c.get("/health").status_code == 401  # signed
    r = c.get("/health", headers=_signed_get())
    assert r.status_code == 200 and r.json()["status"] == "degraded"
    assert "401" in r.json()["components"]["router"]["components"]["jev"]["reason"]

    # HttpRuntimeClient.health talks to it (sync TestClient bridged through a mock transport)
    def handler(req: httpx.Request) -> httpx.Response:
        tr = c.get("/health", headers=dict(req.headers))
        return httpx.Response(tr.status_code, json=tr.json())

    client = HttpRuntimeClient(
        "http://rt", SECRET, client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    assert (await client.health())["status"] == "degraded"


async def test_http_client_health_unreachable_is_reported_not_raised():
    def boom(req):
        raise httpx.ConnectError("refused")

    client = HttpRuntimeClient(
        "http://rt", SECRET, client=httpx.AsyncClient(transport=httpx.MockTransport(boom))
    )
    h = await client.health()
    assert h["status"] == "degraded" and "unreachable" in h["reason"]


class FakeRemote:
    def __init__(self, result):
        self.result = result

    async def invoke(self, request): ...

    async def health(self):
        return self.result


async def test_control_plane_healthz_local_and_remote(env):
    host, _ = env.host()
    host.runtime.router = _degraded_router()
    await host.start_router_checks()
    cfg = HollowConfig(workspace_root=env.tmp / "ws")
    # local mode: runtime health from the in-process host
    app = create_app(host=host, config=cfg, auto_resume_on_grant=False)
    r = TestClient(app).get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "degraded"
    assert r.json()["components"]["runtime"]["components"]["router"]["status"] == "degraded"
    # remote mode: the client's health()
    for result, status in (({"status": "ok"}, "ok"), ({"status": "degraded"}, "degraded")):
        app = create_app(stores=env.stores, client=FakeRemote(result), config=cfg)
        r = TestClient(app).get("/healthz")
        assert r.status_code == 200 and r.json()["status"] == status
        assert r.json()["components"]["control_plane"]["status"] == "ok"
