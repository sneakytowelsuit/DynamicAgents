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


@pytest.mark.skipif(
    not (os.environ.get("HOLLOW_CLAUDE_CLI") and os.environ.get("HOLLOW_LIVE_TESTS") == "1"),
    reason="needs HOLLOW_CLAUDE_CLI and HOLLOW_LIVE_TESTS=1 (spends subscription)",
)
async def test_live_claude_cli(ctx):
    import time
    from pathlib import Path

    from hollow.router import ClaudeCLIClassifier
    from hollow.sources.local import LocalSkillSource

    root = Path(__file__).resolve().parents[2] / "skills"  # noqa: ASYNC240
    catalog = await LocalSkillSource(root).list_skills()
    router = LLMRouter(ClaudeCLIClassifier(timeout=60))
    t0 = time.monotonic()
    r = await router.route("draft release notes for v1.2", catalog, ctx)
    print(f"\nlatency={time.monotonic() - t0:.1f}s usage={r.detail['usage']}")
    print(
        "scores",
        r.detail["scores"],
        "predictions",
        [(p.skill, p.probability) for p in r.predictions],
    )
    assert "release-notes" in [p.skill for p in r.predictions]
