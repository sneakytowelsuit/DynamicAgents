"""Config -> sources: `skills: [{type: mcp, ...}]` builds an McpSkillSource, mixed with local ones
in the CompositeSkillSource the runtime uses."""

from __future__ import annotations

import pytest

from hollow.core.config import ApproverConfig, HollowConfig, McpServerConfig, SourceConfig
from hollow.core.runtime import HollowRuntime
from hollow.identity.broker import StaticCredentialBroker
from hollow.sources import CompositeSkillSource, LocalSkillSource
from hollow.sources.base import SkillSourceError
from hollow.sources.factory import build_sources
from hollow.sources.mcp import McpSkillSource

from .rig import Remote


def config(remote: Remote, **src) -> HollowConfig:
    return HollowConfig(
        skills=[
            SourceConfig(type="local", path="skills"),
            SourceConfig(type="mcp", server="skill-registry", **{"trust": "guarded", **src}),
        ],
        mcp_servers=[McpServerConfig(name="skill-registry", url=remote.url, identity="agent")],
    )


async def test_builds_local_and_mcp_sources_from_config(remote: Remote, stores) -> None:
    cfg = config(
        remote,
        trust="instructions",
        refresh_s=7,
        allowed_servers=["tickets"],
        reviewers=ApproverConfig(roles=["skill-reviewer"], min_level=None),
    )
    local, mcp = build_sources(cfg, stores=stores, broker=StaticCredentialBroker())
    assert isinstance(local, LocalSkillSource) and isinstance(mcp, McpSkillSource)
    assert mcp.name == "mcp:skill-registry"
    assert (mcp.trust, mcp.refresh_s, mcp.allowed_servers) == ("instructions", 7, ("tickets",))
    assert mcp.reviewers.roles == frozenset({"skill-reviewer"}) and mcp.reviewers.min_level is None
    assert mcp.server.url == remote.url


async def test_runtime_lists_remote_skills_next_to_local_ones(remote: Remote, stores) -> None:
    cfg = config(remote, name="demo-skills")
    srcs = build_sources(cfg, stores=stores, broker=StaticCredentialBroker())
    rt = HollowRuntime(cfg, srcs, None, None, lambda plan: None)  # type: ignore[arg-type]
    assert isinstance(rt.sources, CompositeSkillSource)
    names = {m.name: m.source for m in await rt.sources.list_skills()}
    assert names["style-guide"] == "demo-skills" and "release-notes" in names
    assert "text-stats" not in names  # held for review
    bundle = await rt.sources.fetch("style-guide")  # served through the composite
    assert bundle.manifest.source == "demo-skills"


async def test_misconfiguration_fails_clearly(remote: Remote, stores) -> None:
    broker = StaticCredentialBroker()
    with pytest.raises(SkillSourceError, match="needs `server`"):
        build_sources(HollowConfig(skills=[SourceConfig(type="mcp")]), stores=stores, broker=broker)
    with pytest.raises(SkillSourceError, match="unknown mcp_servers"):
        build_sources(
            HollowConfig(skills=[SourceConfig(type="mcp", server="nope")]),
            stores=stores,
            broker=broker,
        )
    with pytest.raises(SkillSourceError, match="stores and a credential broker"):
        build_sources(config(remote), stores=None, broker=None)
