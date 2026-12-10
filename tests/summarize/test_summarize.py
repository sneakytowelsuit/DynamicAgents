import asyncio

import pytest

from hollow.summarize import (
    SYSTEM_PROMPT,
    LLMSummarizer,
    TemplateSummarizer,
    build_summarizer,
    scrub,
    template_summary,
)
from hollow.summarize.llm import CLICompleter

K = dict(skill="deploy-prod", gate="release_ok", reason="needs release approval")
PROMPT = "deploy to prod for jane.doe@example.com using sk-ant-api03-AbCdEf1234567890XyZ"


async def test_template_never_uses_the_prompt():
    out = await TemplateSummarizer().summarize(prompt=PROMPT, **K)
    assert out == "Requests use of skill deploy-prod (gate release_ok): needs release approval"
    assert "jane" not in out and "sk-" not in out
    assert "a protected action" in template_summary(skill=None, gate="g", reason="r")


def completer(text=None, exc=None, seen=None):
    async def run(system, user):
        if seen is not None:
            seen.append((system, user))
        if exc:
            raise exc
        return text

    return run


async def test_llm_summary_is_scrubbed_and_gets_context():
    seen: list = []
    s = LLMSummarizer(
        completer(
            "The requester wants to deploy to prod. Contact jane.doe@example.com "
            "key sk-ant-api03-AbCdEf1234567890XyZ",
            seen=seen,
        )  # fmt: skip
    )
    out = await s.summarize(prompt=PROMPT, **K)
    assert "jane.doe" not in out and "sk-ant" not in out and "deploy to prod" in out
    system, user = seen[0]
    assert system == SYSTEM_PROMPT and "never quote" in system and "credentials" in system
    assert "deploy-prod" in user and "release_ok" in user and PROMPT in user


@pytest.mark.parametrize(
    "bad",
    [
        completer(exc=RuntimeError("down")),
        completer(""),
        completer("deploy to prod for jane.doe@example.com using sk-ant-api03-AbCdEf1234567890XyZ"),
    ],
)
async def test_llm_failure_empty_or_verbatim_quote_falls_back_to_template(bad):
    out = await LLMSummarizer(bad).summarize(prompt=PROMPT, **K)
    assert out == template_summary(**K)


async def test_llm_timeout_falls_back():
    async def slow(system, user):
        await asyncio.sleep(5)
        return "late"

    out = await LLMSummarizer(slow, timeout=0.05).summarize(prompt="p", **K)
    assert out == template_summary(**K)


def test_scrub_redacts_emails_keys_and_long_numbers():
    s = scrub(
        "mail bob@x.io key AKIAIOSFODNN7EXAMPLE card 4111 1111 1111 1111 token ghp_abcdefghij1234"
    )
    assert "bob@" not in s and "AKIA" not in s and "4111" not in s and "ghp_" not in s
    assert len(scrub("a " * 1000)) <= 400


def test_factory_degrades_to_template(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("HOLLOW_CLAUDE_CLI", "/nonexistent")
    assert isinstance(build_summarizer(None), TemplateSummarizer)
    assert isinstance(build_summarizer({}), TemplateSummarizer)
    assert isinstance(build_summarizer({"provider": "template"}), TemplateSummarizer)
    assert isinstance(build_summarizer({"provider": "bogus"}), TemplateSummarizer)
    assert isinstance(build_summarizer({"provider": "auto"}), TemplateSummarizer)  # nothing usable
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    s = build_summarizer({"provider": "auto", "model": "m"})
    assert isinstance(s, LLMSummarizer) and s.model == "m"
    assert isinstance(build_summarizer({"provider": "claude_cli"}), TemplateSummarizer)


async def test_cli_completer_locks_the_sdk_down():
    captured = {}

    class Result:
        is_error = False
        result = "Wants to deploy."

    Result.__name__ = "ResultMessage"

    async def fake_query(*, prompt, options):
        captured["prompt"], captured["options"] = prompt, options
        yield Result()

    out = await CLICompleter(model="m", query_fn=fake_query)("SYS", "USER")
    o = captured["options"]
    assert out == "Wants to deploy." and captured["prompt"] == "USER"
    assert o.tools == [] and o.setting_sources == [] and o.strict_mcp_config is True
    assert o.system_prompt == "SYS" and o.skills == []
