"""Build the SkillSources a HollowConfig asks for (`skills:`)."""

from __future__ import annotations

from hollow.core.config import HollowConfig, SourceConfig
from hollow.core.types import CredentialBroker, SkillSource
from hollow.sources.base import SkillSourceError
from hollow.sources.local import LocalSkillSource


def mcp_source_names(config: HollowConfig) -> list[str]:
    """The names of the configured `type: mcp` sources (what their reviews are filed under)."""
    return [c.name or f"mcp:{c.server}" for c in config.skills if c.type == "mcp"]


def review_source_names(source: object) -> list[str]:
    """Names of the sources under `source` (possibly a composite) that file skill reviews."""
    inner = getattr(source, "sources", None)
    if isinstance(inner, list):
        return [n for s in inner for n in review_source_names(s)]
    return [source.name] if hasattr(source, "reviewers") else []  # type: ignore[attr-defined]


def build_sources(
    config: HollowConfig,
    *,
    stores: object | None = None,
    broker: CredentialBroker | None = None,
    connector: object | None = None,
) -> list[SkillSource]:
    """One source per `skills:` entry. `type: mcp` needs the stores (version cache, approvals,
    audit) and the credential broker; s3/db/git are stubs and are not built here."""
    out: list[SkillSource] = []
    for cfg in config.skills:
        if cfg.type == "local":
            out.append(LocalSkillSource(cfg.path))
        elif cfg.type == "mcp":
            out.append(_mcp(config, cfg, stores, broker, connector))
    return out


def _mcp(
    config: HollowConfig,
    cfg: SourceConfig,
    stores: object | None,
    broker: CredentialBroker | None,
    connector: object | None,
) -> SkillSource:
    from hollow.sources.mcp import McpSkillSource  # lazy: pulls in the MCP client

    if cfg.server is None:
        raise SkillSourceError("skills source of type 'mcp' needs `server` (an mcp_servers name)")
    server = next((m for m in config.mcp_servers if m.name == cfg.server), None)
    if server is None:
        raise SkillSourceError(f"skills source refers to unknown mcp_servers entry {cfg.server!r}")
    if stores is None or broker is None:
        raise SkillSourceError("an mcp skills source needs stores and a credential broker")
    kw = {"connector": connector} if connector is not None else {}
    return McpSkillSource(
        name=cfg.name or f"mcp:{cfg.server}",  # keep in step with mcp_source_names
        server=server.to_spec(),
        versions=stores.skill_versions,  # type: ignore[attr-defined]
        approvals=stores.approvals,  # type: ignore[attr-defined]
        audit=stores.audit,  # type: ignore[attr-defined]
        notifications=stores.notifications,  # type: ignore[attr-defined]
        broker=broker,
        reviewers=cfg.reviewers.to_policy(),
        trust=cfg.trust,
        allowed_servers=cfg.allowed_servers,
        refresh_s=cfg.refresh_s,
        **kw,
    )
