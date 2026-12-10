"""Failure classification, degraded reporting, ERROR-once logging and recovery."""

import logging

import httpx
import pytest

from hollow.router import JevRouter, LayeredRouter, LLMRouter
from hollow.router.health import classify_error

from .conftest import FakeTypeSafe
from .test_routers import FakeClassifier


class HTTPErr(Exception):
    def __init__(self, status, msg="boom"):
        super().__init__(msg)
        self.status = status


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (TimeoutError(), "transient"),
        (ConnectionError("reset"), "transient"),
        (httpx.ConnectError("x"), "transient"),
        (HTTPErr(429), "transient"),
        (HTTPErr(503), "transient"),
        (HTTPErr(401), "config"),
        (HTTPErr(403), "config"),
        (HTTPErr(404), "config"),
        (HTTPErr(400, "unknown model 'x'"), "config"),
        (FileNotFoundError("claude"), "config"),
        (RuntimeError("authentication failed: invalid api key"), "config"),
        (RuntimeError("weird"), "transient"),
    ],
)
def test_classify(exc, kind):
    assert classify_error(exc) == kind


async def test_jev_401_degrades_logs_once_falls_back_and_recovers(skills, ctx, caplog):
    fake = FakeTypeSafe({"review": 0.9}, fail=HTTPErr(401, "invalid api key"))
    jev = JevRouter(fake)
    r = LayeredRouter(jev=jev, llm=LLMRouter(FakeClassifier()))
    caplog.set_level(logging.WARNING)
    for _ in range(25):
        res = await r.route("hello there", skills, ctx)
        assert res.detail["backend_used"] == "llm"  # requests still work
        assert [p.skill for p in res.predictions] == ["review"]
        assert "jev" in res.detail["degraded"] and "401" in res.detail["degraded"]["jev"]
    errors = [x for x in caplog.records if x.levelno == logging.ERROR]
    assert len(errors) == 1 and "jev" in errors[0].getMessage()

    h = await r.health()
    assert h["status"] == "degraded"
    assert h["components"]["jev"]["status"] == "degraded"
    assert "401" in h["components"]["jev"]["reason"]
    assert h["components"]["llm"]["status"] == "ok"

    fake.fail = None  # key fixed
    res = await r.route("hello there", skills, ctx)
    assert res.detail["backend_used"] == "jev" and "degraded" not in res.detail
    assert (await r.health())["status"] == "ok"
    assert any("recovered" in x.getMessage() for x in caplog.records)

    fake.fail = HTTPErr(401, "invalid api key")  # breaks again -> one more ERROR
    await r.route("x", skills, ctx)
    await r.route("x", skills, ctx)
    assert len([x for x in caplog.records if x.levelno == logging.ERROR]) == 2


async def test_transient_failures_do_not_degrade(skills, ctx, caplog):
    jev = JevRouter(FakeTypeSafe(fail=HTTPErr(503)))
    r = LayeredRouter(jev=jev, llm=LLMRouter(FakeClassifier()))
    for _ in range(3):
        res = await r.route("hi", skills, ctx)
        assert res.detail["backend_used"] == "llm" and "degraded" not in res.detail
    assert not [x for x in caplog.records if x.levelno >= logging.ERROR]
    assert (await r.health())["components"]["jev"]["consecutive_transient_failures"] == 3


async def test_startup_probe_detects_bad_key(skills, caplog):
    jev = JevRouter(FakeTypeSafe(fail=HTTPErr(401)))
    r = LayeredRouter(jev=jev)
    out = await r.startup()
    assert out["status"] == "degraded" and out["components"]["jev"]["status"] == "degraded"
    assert len([x for x in caplog.records if x.levelno == logging.ERROR]) == 1

    ok = LayeredRouter(jev=JevRouter(FakeTypeSafe()), llm=LLMRouter(FakeClassifier()))
    out = await ok.startup()
    assert out["status"] == "ok" and out["components"]["jev"]["status"] == "ok"
    assert out["components"]["llm"]["status"] == "unknown"  # not probed: it costs money


async def test_probe_can_be_disabled(skills):
    fake = FakeTypeSafe()
    await LayeredRouter(jev=JevRouter(fake, probe_on_start=False)).startup()
    assert fake.calls == []
    await LayeredRouter(jev=JevRouter(fake)).startup()
    assert len(fake.calls) == 1


async def test_missing_backend_reported(skills):
    r = LayeredRouter(disabled={"jev": "TYPESAFE_API_KEY is not set"})
    h = await r.health()
    assert h["status"] == "degraded"
    assert h["components"]["jev"]["reason"] == "TYPESAFE_API_KEY is not set"
    assert h["components"]["llm"]["status"] == "disabled"


async def test_cli_missing_binary_is_config_error(skills):
    from hollow.router import ClaudeCLIClassifier

    llm = LLMRouter(ClaudeCLIClassifier(cli_path="/nonexistent/claude"))
    h = await LayeredRouter(llm=llm).health()
    assert h["components"]["llm"]["status"] == "degraded"
    assert "not an executable" in h["components"]["llm"]["reason"]
