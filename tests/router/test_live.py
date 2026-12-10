"""Real-network smoke tests; skipped unless the API keys are set."""

import os

import pytest

from hollow.router import AnthropicClassifier, JevRouter, LLMRouter

from .conftest import skill

SKILLS = [
    skill("deploy", "Deploy the service to production"),
    skill("poetry", "Write poems and verse"),
]


@pytest.mark.skipif(not os.environ.get("TYPESAFE_API_KEY"), reason="TYPESAFE_API_KEY not set")
async def test_live_jev(ctx):
    r = await JevRouter().route("Ship the new build to prod", SKILLS, ctx)
    assert "scores" in r.detail and r.detail["scores"]["deploy"] > r.detail["scores"]["poetry"]


@pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="ANTHROPIC_API_KEY not set")
async def test_live_llm(ctx):
    r = await LLMRouter(AnthropicClassifier()).route("Ship the new build to prod", SKILLS, ctx)
    assert "deploy" in [p.skill for p in r.predictions]
