import asyncio
import json
from types import SimpleNamespace

import pytest

from hollow.core.types import Router
from hollow.router import (
    AnthropicClassifier,
    JevRouter,
    LayeredRouter,
    LLMRouter,
    TriggerRouter,
    build_router,
)
from hollow.router.llm import Classification

from .conftest import FakeTypeSafe, skill


async def test_triggers(skills, ctx):
    r = await TriggerRouter().route("Please DEPLOY it", skills, ctx)
    assert [p.skill for p in r.predictions] == ["deploy"]
    assert r.predictions[0].probability == 1.0
    assert isinstance(TriggerRouter(), Router)


async def test_triggers_bad_regex(ctx):
    r = await TriggerRouter().route("x", [skill("a", triggers="(")], ctx)
    assert r.predictions == () and "a" in r.detail["errors"]


async def test_jev_per_skill(skills, ctx):
    fake = FakeTypeSafe({"deploy": 0.9, "review": 0.4, "sql": 0.5})
    r = await JevRouter(fake, threshold=0.5).route("hi", skills, ctx)
    assert [p.skill for p in r.predictions] == ["deploy", "sql"]
    assert r.detail["usage"] == {"input_tokens": 10, "output_tokens": 2}
    assert r.detail["scores"]["review"] == 0.4
    state, qs, model = fake.calls[0]
    assert state == "hi" and set(qs) == {"deploy", "review", "sql"} and model == "jev-latest"
    assert "Deploy the service" in qs["deploy"].criteria["load"]


async def test_jev_batches(ctx):
    many = [skill(f"s{i}") for i in range(5)]
    fake = FakeTypeSafe({"s4": 1.0})
    r = await JevRouter(fake, batch_size=2).route("p", many, ctx)
    assert len(fake.calls) == 3
    assert [p.skill for p in r.predictions] == ["s4"]


async def test_jev_single_choice(skills, ctx):
    fake = FakeTypeSafe({"deploy": 0.7, "review": 0.2, "none": 0.1})
    r = await JevRouter(fake, strategy="single_choice").route("p", skills, ctx)
    assert [p.skill for p in r.predictions] == ["deploy"]
    ((_, qs, _),) = fake.calls
    assert list(qs) == ["skill"] and "none" in qs["skill"].criteria


async def test_jev_truncates_and_context(skills, ctx):
    fake = FakeTypeSafe()
    ctx.extra["router_context"] = "earlier talk"
    await JevRouter(fake, max_prompt_chars=100).route("x" * 1000, skills, ctx)
    state = fake.calls[0][0]
    assert "truncated" in state and "earlier talk" in state and len(state) < 300


class FakeClassifier:
    model = "fake"

    async def classify(self, prompt, skills):
        return Classification([("review", 0.8), ("ghost", 0.9), ("sql", 0.1)], {"n": 1})


async def test_llm_router(skills, ctx):
    r = await LLMRouter(FakeClassifier()).route("p", skills, ctx)
    assert [p.skill for p in r.predictions] == ["review"]
    assert r.backend == "llm:fake"


class FakeMessages:
    def __init__(self, resp):
        self.resp, self.kwargs = resp, None

    async def create(self, **kw):
        self.kwargs = kw
        return self.resp


def _resp(text, stop="end_turn"):
    return SimpleNamespace(
        stop_reason=stop,
        content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(input_tokens=5, output_tokens=7),
    )


async def test_anthropic_classifier(skills):
    msgs = FakeMessages(_resp(json.dumps({"skills": [{"skill": "sql", "probability": 0.95}]})))
    c = AnthropicClassifier(SimpleNamespace(messages=msgs))
    out = await c.classify("p", skills)
    assert out.scores == [("sql", 0.95)] and out.usage["output_tokens"] == 7
    kw = msgs.kwargs
    assert kw["model"] == "claude-haiku-5-5"
    assert kw["output_config"]["effort"] == "low"
    assert kw["output_config"]["format"]["type"] == "json_schema"
    assert not {"temperature", "top_p", "thinking", "output_format"} & set(kw)


async def test_anthropic_refusal(skills):
    c = AnthropicClassifier(SimpleNamespace(messages=FakeMessages(_resp("", "refusal"))))
    with pytest.raises(RuntimeError, match="refused"):
        await c.classify("p", skills)


class Boom:
    name = "boom"

    async def route(self, *a):
        raise RuntimeError("down")


class Slow:
    name = "slow"

    async def route(self, *a):
        await asyncio.sleep(5)


def _jev(p):
    return JevRouter(FakeTypeSafe(p))


def _llm():
    return LLMRouter(FakeClassifier())


async def test_layered_small_uses_jev_and_merges(skills, ctx):
    r = LayeredRouter(jev=_jev({"deploy": 0.6, "review": 0.9}), llm=_llm())
    res = await r.route("please deploy", skills, ctx)
    got = {p.skill: (p.probability, p.backend) for p in res.predictions}
    assert got == {"deploy": (1.0, "triggers"), "review": (0.9, "jev")}
    assert res.detail["path"] == ["triggers", "jev"] and res.detail["errors"] == {}


async def test_layered_large_uses_llm(skills, ctx):
    r = LayeredRouter(jev=_jev({}), llm=_llm(), small_prompt_tokens=10)
    res = await r.route("y" * 400, skills, ctx)
    assert res.detail["path"] == ["triggers", "llm"]
    assert [p.skill for p in res.predictions] == ["review"]


async def test_layered_fallbacks(skills, ctx):
    r = LayeredRouter(jev=Boom(), llm=_llm())
    res = await r.route("deploy", skills, ctx)
    assert res.detail["path"] == ["triggers", "llm"]
    assert "down" in res.detail["errors"]["jev"]
    assert {p.skill for p in res.predictions} == {"deploy", "review"}


async def test_layered_all_fail_triggers_only(skills, ctx):
    r = LayeredRouter(jev=Boom(), llm=Slow(), llm_timeout=0.05)
    res = await r.route("deploy", skills, ctx)
    assert [p.skill for p in res.predictions] == ["deploy"]
    assert set(res.detail["errors"]) == {"jev", "llm"}
    assert "timeout" in res.detail["errors"]["llm"]
    assert res.detail["backend_used"] is None


async def test_layered_jev_skipped_when_too_large(skills, ctx):
    r = LayeredRouter(jev=_jev({"review": 1}), llm=Boom(), jev_context_tokens=10)
    res = await r.route("z" * 400, skills, ctx)
    assert "skipped" in res.detail["errors"]["jev"] and "llm" in res.detail["errors"]


def test_factory(monkeypatch):
    for k in ("TYPESAFE_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert build_router(None) is None and build_router({}) is None
    assert build_router({"kind": "none"}) is None
    assert isinstance(build_router({"kind": "triggers"}), TriggerRouter)
    r = build_router({"kind": "layered"})
    assert isinstance(r, LayeredRouter) and r.jev is None and r.llm is None
    assert isinstance(build_router({"kind": "jev"}), TriggerRouter)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    r = build_router({"threshold": 0.7, "jev": {"strategy": "single_choice"}})
    assert isinstance(r.jev, JevRouter) and r.jev.strategy == "single_choice"
    assert r.jev.threshold == 0.7 and isinstance(r.llm, LLMRouter)
    assert isinstance(r, Router)
    with pytest.raises(ValueError):
        build_router({"kind": "bogus"})
