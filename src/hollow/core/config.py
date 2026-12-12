"""hollow.yaml loading."""

from __future__ import annotations

import importlib
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hollow.core.types import (
    ApproverPolicy,
    IdentityMode,
    McpServerSpec,
    OnDeny,
    RoleHierarchy,
    TrustMode,
)
from hollow.orchestration.config import OrchestratorConfig
from hollow.policy.mapping import MappingError, validate_mapping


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


class PdpConfig(BaseModel):
    """One AuthZEN policy decision point (docs/policy-authzen.md). `url` is the PDP identifier
    (a base URL); the evaluation endpoints are `<url>/access/v1/evaluation[s]` unless
    `discovery` reads them from `<url>/.well-known/authzen-configuration`."""

    model_config = ConfigDict(extra="forbid")
    url: str
    timeout_s: float = Field(default=2.0, gt=0)
    discovery: bool = False
    # Env var NAME holding the bearer token hollow presents to the PDP (never the token itself).
    bearer_env: str | None = None
    # Env var NAME holding a secret shared with the PDP. Set: approvals presented for
    # re-evaluation carry a signed `state` bound to the exact request (hollow.policy.approval).
    approval_key_env: str | None = None

    @field_validator("url")
    @classmethod
    def _http_url(cls, v: str) -> str:
        if not re.match(r"^https?://[^/\s]+", v):
            raise ValueError("pdp url must be an http(s) URL")
        return v


class PolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pdps: dict[str, PdpConfig] = Field(default_factory=dict)


class AuthzenGateConfig(BaseModel):
    """A named gate that asks a PDP. Usable anywhere a Python gate name is (hollow-requires,
    hollow-tool-requires, tool_gates, skill_gates, preconditions)."""

    model_config = ConfigDict(extra="forbid")
    pdp: str  # a `policy.pdps` key
    on_deny: OnDeny = OnDeny.DENY  # ask: an approvable (ARAP) denial opens a hollow approval
    approvers: ApproverConfig | None = None  # ask mode; None -> rbac.default_approvers
    scope: Literal["call", "tool"] = "call"  # TOOL stage, ask mode
    message: str | None = None
    description: str | None = None
    # A denial is approvable when the PDP says so (ARAP `context.access_request`). Only for a
    # PDP that says nothing does this decide: true = such denials may be requested (ask mode).
    requestable_by_default: bool = False
    # Keys of `trusted_attributes` (operator-set, never client input) sent as subject properties.
    subject_attributes: list[str] = Field(default_factory=list)
    # Send the caller's UNTRUSTED client_hints, labelled `context.client_hints`. Off by default.
    client_hints: bool = False


class AuthzenMappingConfig(BaseModel):
    """COAZ `x-authzen-mapping` for one tool (operator-authored; see hollow.policy.mapping)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    mapping: dict[str, Any] = Field(alias="x-authzen-mapping")
    # Approvers see the top-level arguments the mapping reads, in addition to `approver_fields`.
    approvers_see_mapped_args: bool = False

    @field_validator("mapping")
    @classmethod
    def _valid(cls, v: dict[str, Any]) -> dict[str, Any]:
        try:
            validate_mapping(v)
        except MappingError as e:
            raise ValueError(str(e)) from None
        return v


_DURATION = re.compile(r"^(\d+)([smhd])$")
_UNIT_S = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration_s(text: str) -> int:
    """`24h`, `30m`, `7d`, `90s` (Dogwood's four units) -> seconds."""
    m = _DURATION.match(text.strip())
    if m is None or int(m.group(1)) <= 0:
        raise ValueError(f"{text!r} is not a duration like 90s, 30m, 24h or 7d")
    return int(m.group(1)) * _UNIT_S[m.group(2)]


class TagConfig(BaseModel):
    """A derived tag stamped on the history events of matching calls (docs/policy-dogwood.md).
    `tools` are fnmatch globs over full tool names (as the harness spells them). With `field`
    and `glob`, only calls whose argument `field` (a string) matches one of the path globs
    (`**` crosses directories) get the tag; without them every call to those tools does."""

    model_config = ConfigDict(extra="forbid")
    tool: str | None = None  # shorthand for a single entry of `tools`
    tools: list[str] = Field(default_factory=list)
    field: str | None = None
    glob: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _shape(self) -> TagConfig:
        if self.tool is not None:
            self.tools = [self.tool, *self.tools]
            self.tool = None
        if not self.tools:
            raise ValueError("a tag needs `tool` or `tools`")
        if bool(self.field) != bool(self.glob):
            raise ValueError("`field` and `glob` go together")
        return self


class HistoryConfig(BaseModel):
    """The event history Dogwood gates replay (docs/policy-dogwood.md). Only what is declared here
    is recorded about arguments: nothing else from a call's arguments is ever stored."""

    model_config = ConfigDict(extra="forbid")
    # None: on when any `dogwood_gates` exist. True records even without a gate, False never.
    enabled: bool | None = None
    # fnmatch glob over full tool names -> argument names kept on the tool's events. An entry
    # may carry a type: `days:long`, `dry_run:bool` (default string; a value that does not
    # fit the type is left out of the event).
    record_fields: dict[str, list[str]] = Field(default_factory=dict)
    tags: dict[str, TagConfig] = Field(default_factory=dict)
    # How far back a policy may look (Dogwood `max_window`; `max_horizon` caps nested windows
    # and is also how long events are kept). A policy over the limit refuses to start.
    max_window: str = "24h"
    max_horizon: str | None = None  # default: max_window
    # Hard stop for one replay: more events than this inside the horizon fails the gate closed.
    max_replay_events: int = Field(default=5000, gt=0)

    @field_validator("max_window", "max_horizon")
    @classmethod
    def _duration(cls, v: str | None) -> str | None:
        if v is not None:
            parse_duration_s(v)
        return v

    @field_validator("record_fields")
    @classmethod
    def _field_types(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        for pat, names in v.items():
            for n in names:
                name, _, typ = n.partition(":")
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or typ not in (
                    "",
                    "string",
                    "long",
                    "bool",
                ):
                    raise ValueError(
                        f"record_fields[{pat!r}]: {n!r} is not `name` or `name:string|long|bool`"
                    )
        return v

    @field_validator("tags")
    @classmethod
    def _tag_names(cls, v: dict[str, TagConfig]) -> dict[str, TagConfig]:
        for n in v:
            if not re.fullmatch(r"[a-z][a-z0-9_]*", n):
                raise ValueError(f"tag name {n!r} must be lower-case letters, digits and _")
        return v

    @property
    def window_s(self) -> int:
        return parse_duration_s(self.max_window)

    @property
    def horizon_s(self) -> int:
        return parse_duration_s(self.max_horizon or self.max_window)


class DogwoodGateConfig(BaseModel):
    """A named gate that evaluates a Dogwood policy over the event history. Usable anywhere a
    Python gate name is (hollow-requires, hollow-tool-requires, tool_gates, skill_gates,
    preconditions)."""

    model_config = ConfigDict(extra="forbid")
    policy: str  # path to the .dw policy (relative paths: from the hollow.yaml directory)
    # Whose history the policy sees: principal = every session of the caller, session = this one.
    scope: Literal["principal", "session"] = "principal"
    on_deny: OnDeny = OnDeny.DENY  # ask: a denial the policy marks remediable opens an approval
    approvers: ApproverConfig | None = None  # ask mode; a policy annotation can narrow it
    approval_scope: Literal["call", "tool"] = "call"  # TOOL stage, ask mode (as authzen `scope`)
    message: str | None = None
    description: str | None = None
    # A denial no forbid claims (no permit matched) is approvable only when this is true.
    requestable_by_default: bool = False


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
    # tool name (glob, bare) -> COAZ x-authzen-mapping for authzen gates on this server's tools
    authzen_mappings: dict[str, AuthzenMappingConfig] = Field(default_factory=dict)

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
            dict(self.authzen_mappings),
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
    # None: the harness adapter's own default (its HarnessProfile.base_tools)
    base_tools: list[str] | None = None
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
    # Standards-based policy gates (docs/policy-authzen.md): PDPs, the gates that ask them, and
    # per-tool COAZ mappings for built-in/gateway-local tools (globs over full names; MCP tools
    # use mcp_servers[].authzen_mappings).
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    authzen_gates: dict[str, AuthzenGateConfig] = Field(default_factory=dict)
    authzen_mappings: dict[str, AuthzenMappingConfig] = Field(default_factory=dict)
    # Dogwood policy gates over an append-only event history (docs/policy-dogwood.md).
    history: HistoryConfig = Field(default_factory=HistoryConfig)
    dogwood_gates: dict[str, DogwoodGateConfig] = Field(default_factory=dict)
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

    @model_validator(mode="after")
    def _authzen_refs(self) -> HollowConfig:
        for name, g in self.authzen_gates.items():
            if g.pdp not in self.policy.pdps:
                known = ", ".join(sorted(self.policy.pdps)) or "none declared"
                raise ValueError(
                    f"authzen_gates[{name!r}] names unknown pdp {g.pdp!r} (policy.pdps: {known})"
                )
        clash = sorted(set(self.dogwood_gates) & set(self.authzen_gates))
        if clash:
            raise ValueError(f"gate name(s) declared as both authzen and dogwood gates: {clash}")
        return self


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
    data = apply_env_overrides(data)
    gates = data.get("dogwood_gates")
    if isinstance(gates, dict):  # policy paths are relative to the config file, like skills
        data["dogwood_gates"] = {
            k: {**g, "policy": str(p.resolve().parent / g["policy"])}
            if isinstance(g, dict)
            and isinstance(g.get("policy"), str)
            and not Path(g["policy"]).is_absolute()
            else g
            for k, g in gates.items()
        }
    return HollowConfig.model_validate(data)


def _env_key(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def apply_env_overrides(
    data: dict[str, Any], env: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Deployment-specific URLs without a second hollow.yaml (e.g. inside containers, where
    services are reached by name, not localhost):

    * HOLLOW_MCP_<NAME>_URL          -> mcp_servers[name].url   (e.g. HOLLOW_MCP_TICKETS_URL)
    * HOLLOW_PDP_<NAME>_URL          -> policy.pdps[name].url   (e.g. HOLLOW_PDP_CEDAR_DEMO_URL)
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
    pdps = dict((out.get("policy") or {}).get("pdps") or {})
    for name, pdp in pdps.items():
        url = env.get(f"HOLLOW_PDP_{_env_key(str(name))}_URL")
        if url:
            pdps[name] = {**pdp, "url": url}
    if pdps:
        out["policy"] = {**out["policy"], "pdps": pdps}
    ident = dict(out.get("identity") or {})
    for key, var in (("issuer", "HOLLOW_IDENTITY_ISSUER"),
                     ("token_endpoint", "HOLLOW_IDENTITY_TOKEN_ENDPOINT")):  # fmt: skip
        if env.get(var):
            ident[key] = env[var]
    if ident:
        out["identity"] = ident
    return out


def import_gate_modules(config: HollowConfig) -> None:
    """Import each `gate_modules` entry so its `@gate` decorators register, then register the
    config-declared `authzen_gates` in the default registry."""
    for mod in config.gate_modules:
        importlib.import_module(mod)
    if config.authzen_gates:
        from hollow.core.gates import default_registry
        from hollow.policy.gate import register_authzen_gates

        register_authzen_gates(default_registry, config)
    if config.dogwood_gates:
        from hollow.core.gates import default_registry
        from hollow.policy.dogwood import register_dogwood_gates

        register_dogwood_gates(default_registry, config)
