"""hollow.yaml loading."""

from __future__ import annotations

import importlib
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hollow.core.types import (
    ApproverPolicy,
    IdentityMode,
    McpServerSpec,
    OnDeny,
    RoleHierarchy,
    TrustMode,
)
from hollow.orchestration.config import OrchestratorConfig


class ApproverConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    roles: list[str] = Field(default_factory=list)
    min_level: str | None = "admin"
    allow_self: bool = False

    def to_policy(self) -> ApproverPolicy:
        return ApproverPolicy(frozenset(self.roles), self.min_level, self.allow_self)


class SourceConfig(BaseModel):
    """One skill source. `type: local` uses `path`; `type: mcp` reads skills from an MCP server
    (SEP-2640, docs/wave4.md §2) named in `server` (an `mcp_servers` entry, so URL overrides,
    identity mode and audit apply); other types read `options`."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["local", "s3", "db", "git", "mcp"] = "local"
    path: str = "skills"
    options: dict[str, Any] = Field(default_factory=dict)
    # --- type: mcp ---
    server: str | None = None
    name: str | None = None  # SkillSource.name; defaults to "mcp:<server>"
    trust: TrustMode = "strict"  # SEP-2640; guarded/trusted/instructions are opt-in deviations
    # Who reviews held updates. Admin-only today; set roles/min_level per source to delegate.
    reviewers: ApproverConfig = Field(default_factory=ApproverConfig)
    refresh_s: float = Field(default=300.0, gt=0)  # how often skills/list is re-read
    # Servers this source's skills may reach (allowed-tools/hollow-mcp outside it are dropped).
    allowed_servers: list[str] = Field(default_factory=list)


class RBACConfig(BaseModel):
    """Job-level hierarchy (lowest first) + the approver policy for ASK gates that declare none."""

    model_config = ConfigDict(extra="forbid")
    levels: list[str] = Field(default_factory=lambda: list(RoleHierarchy().levels))
    default_approvers: ApproverConfig = Field(default_factory=ApproverConfig)
    # A granted approval stops counting this many seconds after it was requested (default 7 days).
    approval_ttl_s: float = Field(default=7 * 24 * 3600.0, gt=0)

    def hierarchy(self) -> RoleHierarchy:
        return RoleHierarchy(tuple(self.levels))


class ProblemsConfig(BaseModel):
    """RFC 9457 problem types are `base_uri` + slug. Set to `https://<host>/api/problems/` to
    make the type URIs dereferenceable (the API serves them)."""

    model_config = ConfigDict(extra="forbid")
    base_uri: str = "urn:hollow:problem:"


#: The gateway's built-in server for skill-script tools (`mcp__skills__<skill>__<script>`);
#: must equal hollow.gateway.skilltools.SERVER_NAME (asserted in tests).
RESERVED_MCP_SERVER = "skills"


class McpServerConfig(BaseModel):
    """One downstream MCP server exposed through the hollow gateway (docs/phase3-*.md)."""

    model_config = ConfigDict(extra="forbid")
    name: str
    url: str
    identity: IdentityMode = IdentityMode.AGENT
    audience: str | None = None
    scopes: list[str] = Field(default_factory=list)
    tool_identity: dict[str, IdentityMode] = Field(default_factory=dict)
    description: str = ""
    # tool name (fnmatch glob, without the mcp__<server>__ prefix) -> gate names
    tool_gates: dict[str, list[str]] = Field(default_factory=dict)
    # tool name (glob, bare) -> top-level argument names approvers see verbatim on a request
    approver_fields: dict[str, list[str]] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _not_reserved(cls, v: str) -> str:
        if v == RESERVED_MCP_SERVER:
            raise ValueError(
                f"mcp server name {v!r} is reserved for hollow's built-in skill-tools server"
            )
        return v

    def to_spec(self) -> McpServerSpec:
        return McpServerSpec(
            self.name,
            self.url,
            self.identity,
            self.audience,
            tuple(self.scopes),
            dict(self.tool_identity),
            self.description,
            {k: tuple(v) for k, v in self.tool_gates.items()},
            {k: tuple(v) for k, v in self.approver_fields.items()},
        )


class SkillGateRule(BaseModel):
    """Operator gates added to every skill whose name matches the `skill_gates` key (docs: DESIGN.md
    "Operator skill gates"). UNION semantics: a skill's own `hollow-requires`,
    `hollow-on-deny` and `hollow-tool-requires` can add to these but never remove or weaken them."""

    model_config = ConfigDict(extra="forbid")
    requires: list[str] = Field(default_factory=list)  # LOAD-stage gates
    # Floor for the skill's on-deny mode (strictest wins: halt > deny > ask). Applies to LOAD.
    on_deny: OnDeny | None = None
    # tool name or glob (full harness name) -> gate names, merged into the skill's own
    tool_requires: dict[str, list[str]] = Field(default_factory=dict)


class ApprovalsConfig(BaseModel):
    """Approvals v2 knobs (docs/approvals-v2.md)."""

    model_config = ConfigDict(extra="forbid")
    decision_deadline_s: float = Field(default=7 * 24 * 3600.0, gt=0)  # REQUESTED -> EXPIRED
    rerequest_cooldown_s: float = Field(default=300.0, ge=0)
    max_rerequests: int = Field(default=3, ge=0)
    summary_review: Literal["required", "optional"] = "required"
    summarizer: dict[str, Any] = Field(default_factory=dict)  # opaque; summarizer factory
    standing_max_duration_s: float = Field(default=30 * 24 * 3600.0, gt=0)


class HollowConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skills: list[SourceConfig] = Field(default_factory=lambda: [SourceConfig()])
    on_conflict: Literal["error", "first"] = "error"  # skill name collisions across sources
    gate_modules: list[str] = Field(default_factory=list)  # dotted paths, imported at startup
    preconditions: list[str] = Field(default_factory=list)  # global gate names
    base_tools: list[str] = Field(default_factory=lambda: ["Skill", "Read", "Glob", "Grep"])
    router: dict[str, Any] = Field(default_factory=dict)  # opaque; router factory reads it
    harness: dict[str, Any] = Field(default_factory=dict)  # opaque; adapter reads it
    workspace_root: Path = Path(".state/sessions")
    gate_timeout_s: float = 10.0
    # Where, relative to the session workspace, the harness discovers skills.
    skills_subdir: str = ".claude/skills"
    rbac: RBACConfig = Field(default_factory=RBACConfig)
    problems: ProblemsConfig = Field(default_factory=ProblemsConfig)
    approvals: ApprovalsConfig = Field(default_factory=ApprovalsConfig)
    mcp_servers: list[McpServerConfig] = Field(default_factory=list)
    # Operator gates on harness built-in tools (fnmatch glob -> gate names), e.g.
    # {"Bash": ["shell_ok"]}. MCP tools are gated per server (mcp_servers[].tool_gates).
    tool_gates: dict[str, list[str]] = Field(default_factory=dict)
    # Operator gate overlay per skill (name or fnmatch glob), applied to local and remote skills
    # alike inside the GateEngine. Union with whatever the skill declares; never weakened by it.
    skill_gates: dict[str, SkillGateRule] = Field(default_factory=dict)
    # Same shape, for harness built-ins and gateway-local tools (globs over full names): the
    # top-level argument names approvers see verbatim. MCP tools: mcp_servers[].approver_fields.
    approver_fields: dict[str, list[str]] = Field(default_factory=dict)
    # Operator-set values exposed to gates as `ctx.request.trusted` (never from a request).
    trusted_attributes: dict[str, Any] = Field(default_factory=dict)
    # Skill-script isolation (docs/identity.md): auto = bubblewrap when usable, else none with a
    # loud warning; bwrap = require it (refuse to start otherwise); none = same uid/filesystem.
    script_sandbox: Literal["auto", "bwrap", "none"] = "auto"
    script_sandbox_network: bool = False  # bwrap only: let scripts use the network
    # Parsed by hollow.identity.load_identity_config (secrets are env var NAMES, not values).
    identity: dict[str, Any] | None = None
    # outbox (default) | temporal; env HOLLOW_ORCHESTRATOR / HOLLOW_TEMPORAL_* override it.
    orchestrator: OrchestratorConfig = Field(default_factory=OrchestratorConfig)


def default_config() -> HollowConfig:
    return HollowConfig()


def load_config(path: str | Path) -> HollowConfig:
    """Load hollow.yaml. A missing file yields the default config; bad content raises
    pydantic.ValidationError (or ValueError if the YAML isn't a mapping)."""
    p = Path(path)
    if not p.exists():
        return default_config()
    data = yaml.safe_load(p.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{p}: top level must be a mapping")
    return HollowConfig.model_validate(apply_env_overrides(data))


def _env_key(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def apply_env_overrides(
    data: dict[str, Any], env: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Deployment-specific URLs without a second hollow.yaml (e.g. inside containers, where
    services are reached by name, not localhost):

    * HOLLOW_MCP_<NAME>_URL          -> mcp_servers[name].url   (e.g. HOLLOW_MCP_TICKETS_URL)
    * HOLLOW_IDENTITY_ISSUER         -> identity.issuer
    * HOLLOW_IDENTITY_TOKEN_ENDPOINT -> identity.token_endpoint (internal URL; issuer unchanged)
    """
    env = os.environ if env is None else env
    out = dict(data)
    servers = []
    for srv in out.get("mcp_servers") or []:
        srv = dict(srv)
        url = env.get(f"HOLLOW_MCP_{_env_key(str(srv.get('name', '')))}_URL")
        if url:
            srv["url"] = url
        servers.append(srv)
    if servers:
        out["mcp_servers"] = servers
    ident = dict(out.get("identity") or {})
    for key, var in (("issuer", "HOLLOW_IDENTITY_ISSUER"),
                     ("token_endpoint", "HOLLOW_IDENTITY_TOKEN_ENDPOINT")):  # fmt: skip
        if env.get(var):
            ident[key] = env[var]
    if ident:
        out["identity"] = ident
    return out


def import_gate_modules(config: HollowConfig) -> None:
    """Import each `gate_modules` entry so its `@gate` decorators register."""
    for mod in config.gate_modules:
        importlib.import_module(mod)
