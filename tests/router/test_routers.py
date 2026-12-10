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
    assert got == {"deploy": (0.6, "jev"), "review": (0.9, "jev")}
    assert res.detail["path"] == ["triggers", "jev"] and res.detail["errors"] == {}


async def test_layered_triggers_do_not_override_model(skills, ctx):
    """Name-mention traps fire triggers; the model's verdict wins by default."""
    r = LayeredRouter(jev=_jev({}))
    res = await r.route("poem about how to deploy", skills, ctx)
    assert res.predictions == () and res.detail["triggers"]["matched"] == ["deploy"]
    u = LayeredRouter(jev=_jev({}), trigger_mode="union")
    assert [p.skill for p in (await u.route("deploy", skills, ctx)).predictions] == ["deploy"]


async def test_layered_triggers_used_when_no_model_answers(skills, ctx):
    res = await LayeredRouter(jev=Boom(), llm=Boom()).route("deploy", skills, ctx)
    assert [p.skill for p in res.predictions] == ["deploy"] and res.detail["triggers_used"]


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
    assert {p.skill for p in res.predictions} == {"review"}  # triggers are fallback-only


async def test_layered_all_fail_triggers_only(skills, ctx):
    r = LayeredRouter(jev=Boom(), llm=Slow(), llm_timeout=0.05)
    res = await r.route("deploy", skills, ctx)
    assert [p.skill for p in res.predictions] == ["deploy"]
    assert set(res.detail["errors"]) == {"jev", "llm"}
    assert "timeout" in res.detail["errors"]["llm"]
    assert res.detail["backend_used"] is None


async def test_layered_oversized_prompt_goes_to_llm_first(skills, ctx):
    r = LayeredRouter(jev=_jev({"deploy": 1}), llm=_llm(), jev_max_prompt_tokens=10)
    res = await r.route("z" * 400, skills, ctx)
    assert res.detail["path"] == ["triggers", "llm"] and res.detail["chosen"] == "llm"
    assert "exceeds Jev budget" in res.detail["jev_skipped"]


async def test_layered_oversized_falls_back_to_truncated_jev(skills, ctx):
    r = LayeredRouter(jev=_jev({"review": 1}), llm=Boom(), jev_max_prompt_tokens=10)
    res = await r.route("z" * 400, skills, ctx)
    assert res.detail["path"] == ["triggers", "jev"] and res.detail["jev_truncated"]
    assert "llm" in res.detail["errors"]


async def test_layered_jev_primary_for_medium_prompts(skills, ctx):
    """Previously >2000 tokens went to the LLM; now Jev handles everything that fits."""
    r = LayeredRouter(jev=_jev({"review": 1}), llm=Boom())
    res = await r.route("z" * 40_000, skills, ctx)  # ~10k tokens
    assert res.detail["backend_used"] == "jev" and res.detail["jev_limit_tokens"] > 20_000


def test_jev_limit_auto_accounts_for_margin_and_overhead(skills):
    r = LayeredRouter(jev_context_tokens=32_000, jev_safety_margin_tokens=4_000)
    limit = r.jev_limit(skills)
    assert 27_000 < limit < 28_000
    assert LayeredRouter(jev_max_prompt_tokens=123).jev_limit(skills) == 123


def _no_backends(monkeypatch):
    """Nothing available: no keys, no CLI env var, and no SDK-bundled claude binary."""
    for k in ("TYPESAFE_API_KEY", "ANTHROPIC_API_KEY", "HOLLOW_CLAUDE_CLI"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr("hollow.router.factory._bundled_cli_present", lambda: False)


def test_factory(monkeypatch):
    _no_backends(monkeypatch)
    assert build_router(None) is None and build_router({}) is None
    assert build_router({"kind": "none"}) is None
    assert isinstance(build_router({"kind": "triggers"}), TriggerRouter)
    r = build_router({"kind": "layered"})
    assert isinstance(r, LayeredRouter) and r.jev is None and r.llm is None
    assert set(r.disabled) == {"jev", "llm"}  # key/binary absence is reported, not silent
    assert isinstance(build_router({"kind": "jev"}), TriggerRouter)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    r = build_router({"threshold": 0.7, "jev": {"strategy": "single_choice"}})
    assert isinstance(r.jev, JevRouter) and r.jev.strategy == "single_choice"
    assert r.jev.threshold == 0.7 and isinstance(r.llm, LLMRouter)
    assert isinstance(r, Router)
    with pytest.raises(ValueError):
        build_router({"kind": "bogus"})


# ---- Claude CLI classifier -------------------------------------------------------------


def _fake_query(result=None, *, delay=0.0, seen=None):
    from claude_agent_sdk import ResultMessage

    async def q(*, prompt, options=None, **_):
        if seen is not None:
            seen.append((prompt, options))
        if delay:
            await asyncio.sleep(delay)
        yield result or ResultMessage(
            subtype="success",
            duration_ms=5,
            duration_api_ms=4,
            is_error=False,
            num_turns=1,
            session_id="s",
            total_cost_usd=0.001,
            usage={"input_tokens": 3},
            structured_output={"skills": [{"skill": "deploy", "probability": 0.9}]},
        )

    return q


async def test_cli_classifier(skills, ctx):
    from hollow.router import ClaudeCLIClassifier

    seen: list = []
    c = ClaudeCLIClassifier(cli_path="/bin/claude", query_fn=_fake_query(seen=seen))
    r = await LLMRouter(c).route("ship it", skills, ctx)
    assert [p.skill for p in r.predictions] == ["deploy"]
    assert r.detail["usage"]["cost_usd"] == 0.001 and r.detail["usage"]["input_tokens"] == 3
    o = seen[0][1]
    assert o.tools == [] and o.setting_sources == [] and o.skills == []
    assert o.strict_mcp_config and o.model == "claude-haiku-5-5" and o.cli_path == "/bin/claude"
    assert (
        "deploy"
        in o.output_format["schema"]["properties"]["skills"]["items"]["properties"]["skill"]["enum"]
    )


async def test_cli_text_fallback_and_errors(skills):
    from claude_agent_sdk import ResultMessage

    from hollow.router import ClaudeCLIClassifier

    def res(**kw):
        base = dict(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
            num_turns=1, session_id="s",
        )  # fmt: skip
        return ResultMessage(**{**base, **kw})

    txt = res(result='{"skills": [{"skill": "sql", "probability": 0.7}]}')
    out = await ClaudeCLIClassifier(query_fn=_fake_query(txt)).classify("x", skills)
    assert out.scores == [("sql", 0.7)]
    for bad in (res(result="not json"), res(is_error=True, subtype="error_max_turns")):
        with pytest.raises(RuntimeError):
            await ClaudeCLIClassifier(query_fn=_fake_query(bad)).classify("x", skills)
    with pytest.raises(TimeoutError):
        await ClaudeCLIClassifier(timeout=0.01, query_fn=_fake_query(delay=1)).classify("x", skills)


async def test_layered_falls_back_when_cli_fails(skills, ctx):
    from hollow.router import ClaudeCLIClassifier

    c = ClaudeCLIClassifier(timeout=0.01, query_fn=_fake_query(delay=1))
    r = await LayeredRouter(llm=LLMRouter(c), llm_timeout=1).route("hello", skills, ctx)
    assert "llm" in r.detail["errors"] and r.detail["backend_used"] is None


def test_factory_llm_provider(monkeypatch, tmp_path):
    from hollow.router import ClaudeCLIClassifier

    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    _no_backends(monkeypatch)
    cfg = {"kind": "llm"}
    assert isinstance(build_router(cfg), TriggerRouter)  # auto, nothing available
    monkeypatch.setenv("HOLLOW_CLAUDE_CLI", str(fake))
    r = build_router(cfg)
    assert isinstance(r, LLMRouter) and isinstance(r.classifier, ClaudeCLIClassifier)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert isinstance(build_router(cfg).classifier, AnthropicClassifier)  # key wins in auto
    forced = build_router({"kind": "llm", "llm": {"provider": "claude_cli"}})
    assert isinstance(forced.classifier, ClaudeCLIClassifier)
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert isinstance(
        build_router({"kind": "llm", "llm": {"provider": "anthropic"}}), TriggerRouter
    )
    monkeypatch.setenv("HOLLOW_CLAUDE_CLI", "/nonexistent")
    assert isinstance(
        build_router({"kind": "llm", "llm": {"provider": "claude_cli"}}), TriggerRouter
    )


def test_factory_uses_sdk_bundled_cli_when_env_unset(monkeypatch):
    """Containers: HOLLOW_CLAUDE_CLI unset, so the SDK-bundled CLI is used (cli_path None)."""
    from hollow.router import ClaudeCLIClassifier

    _no_backends(monkeypatch)
    monkeypatch.setattr("hollow.router.factory._bundled_cli_present", lambda: True)
    r = build_router({"kind": "llm"})
    assert isinstance(r, LLMRouter) and isinstance(r.classifier, ClaudeCLIClassifier)


def test_factory_layered_limits_and_deprecated_key(monkeypatch, caplog):
    _no_backends(monkeypatch)
    r = build_router({"layered": {"jev_max_prompt_tokens": 5000, "jev_safety_margin_tokens": 1}})
    assert r.jev_max_prompt_tokens == 5000 and r.jev_safety_margin_tokens == 1
    assert build_router({"layered": {}}).jev_max_prompt_tokens is None
    with pytest.warns(DeprecationWarning, match="small_prompt_tokens"):
        old = build_router({"layered": {"small_prompt_tokens": 1234}})
    assert old.jev_max_prompt_tokens == 1234
    with pytest.warns(DeprecationWarning):  # the new key wins when both are present
        both = build_router({"layered": {"small_prompt_tokens": 1, "jev_max_prompt_tokens": 9}})
    assert both.jev_max_prompt_tokens == 9


def test_factory_probe_defaults(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    r = build_router({"kind": "layered"})
    assert r.jev.probe_on_start is True and r.llm.probe_on_start is False
    r = build_router({"kind": "layered", "probe_on_start": False})
    assert r.jev.probe_on_start is False
    r = build_router({"llm": {"probe_on_start": True}, "kind": "layered"})
    assert r.llm.probe_on_start is True
