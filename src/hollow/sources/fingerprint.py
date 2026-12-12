"""Capability fingerprints of skill bundles, their diffs, and the policy a source applies.

A fingerprint is what a skill version can DO (tools, servers, gates, scripts), independent of
its prose (docs/wave4.md section 2). `describe_change` is what a reviewer reads. A `strict`
source holds every change; `guarded` applies text-only updates and holds the rest.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath

import yaml

from hollow.core.skills import META_MCP, SKILL_FILE, mcp_servers_of, split_frontmatter
from hollow.core.types import META_TOOL_REQUIRES, CapabilityFingerprint, SkillManifest, TrustMode

log = logging.getLogger(__name__)

SCRIPTS_DIR = "scripts"
#: Files with these suffixes are code wherever they sit in the bundle (a script is a script
#: even when a remote author puts it outside `scripts/`).
SCRIPT_SUFFIXES = frozenset({".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".ts", ".rb", ".pl"})
#: The built-in gateway server that exposes typed skill-script tools (hollow.gateway.skilltools).
BUILTIN_SKILLS_SERVER = "skills"
#: Frontmatter fields the host or its harness would act on declaratively (SEP-2640 "No implicit
#: local execution" (a): hosts MUST ignore or approval-gate them). Always removed.
DECLARATIVE_EXEC_FIELDS = ("hooks",)


def is_script(rel: str, data: bytes = b"") -> bool:
    p = PurePosixPath(rel)
    return (
        (p.parts[0] == SCRIPTS_DIR and len(p.parts) > 1)
        or p.suffix.lower() in SCRIPT_SUFFIXES
        or data.startswith(b"#!")
    )


def parse_tool_requires(raw: str) -> frozenset[tuple[str, str]]:
    """`"<tool>=<gate>[,<gate>] ..."` -> {(tool, gate)}."""
    out: set[tuple[str, str]] = set()
    for item in raw.split():
        tool, _, gates = item.partition("=")
        for g in gates.split(","):
            if tool and g:
                out.add((tool, g))
    return frozenset(out)


def fingerprint(manifest: SkillManifest, files: Mapping[str, bytes]) -> CapabilityFingerprint:
    tool_requires = {(t, g) for t, gs in manifest.tool_requires.items() for g in gs}
    tool_requires |= parse_tool_requires(manifest.metadata.get(META_TOOL_REQUIRES, ""))
    return CapabilityFingerprint(
        allowed_tools=frozenset(manifest.allowed_tools),
        mcp_servers=frozenset(mcp_servers_of(manifest)),
        requires=frozenset(manifest.requires),
        on_deny=manifest.on_deny.value if manifest.on_deny else None,
        tool_requires=frozenset(tool_requires),
        scripts=frozenset(
            (rel, hashlib.sha256(data).hexdigest())
            for rel, data in files.items()
            if is_script(rel, data)
        ),
    )


def is_text_only(fp: CapabilityFingerprint) -> bool:
    """Nothing in it can act: no scripts, tools, servers or per-tool gates. (Gates and on-deny
    only restrict, so they do not count.)"""
    return not (fp.scripts or fp.allowed_tools or fp.mcp_servers or fp.tool_requires)


def _items(prefix: str, values: Iterable[str]) -> list[str]:
    vs = sorted(values)
    return [f"{prefix} {v}" for v in vs]


def diff(old: CapabilityFingerprint | None, new: CapabilityFingerprint) -> list[str]:
    """Human-readable changes from `old` to `new` ("adds tool X", "script Y changed", ...).
    Empty when the fingerprints are equal. `old=None` describes a first version."""
    old = old or CapabilityFingerprint()
    out: list[str] = []
    out += _items("adds tool", new.allowed_tools - old.allowed_tools)
    out += _items("removes tool", old.allowed_tools - new.allowed_tools)
    out += _items("adds server", new.mcp_servers - old.mcp_servers)
    out += _items("removes server", old.mcp_servers - new.mcp_servers)
    out += _items("adds gate", new.requires - old.requires)
    out += _items("removes gate", old.requires - new.requires)
    if new.on_deny != old.on_deny:
        out.append(f"on-deny {old.on_deny or 'unset'} -> {new.on_deny or 'unset'}")
    for t, g in sorted(new.tool_requires - old.tool_requires):
        out.append(f"adds tool gate {g} on {t}")
    for t, g in sorted(old.tool_requires - new.tool_requires):
        out.append(f"removes tool gate {g} on {t}")
    old_scripts, new_scripts = dict(old.scripts), dict(new.scripts)
    for path in sorted(new_scripts.keys() - old_scripts.keys()):
        out.append(f"adds script {path}")
    for path in sorted(old_scripts.keys() - new_scripts.keys()):
        out.append(f"removes script {path}")
    for path in sorted(
        p for p in new_scripts.keys() & old_scripts.keys() if new_scripts[p] != old_scripts[p]
    ):
        out.append(f"script {path} changed")
    return out


def describe_change(old: CapabilityFingerprint | None, new: CapabilityFingerprint) -> str:
    """One line for the reviewer: `diff` joined with '; ', or a note for a text-only change."""
    parts = diff(old, new)
    if old is None:
        return "first version: " + ("; ".join(parts) if parts else "text only")
    return "; ".join(parts) if parts else "text only (no capability change)"


# --------------------------------------------------------------------------- source policy


@dataclass
class PolicyResult:
    files: dict[str, bytes]
    notes: list[str] = field(default_factory=list)  # one per thing dropped (also logged)


def _server_of(tool_pattern: str) -> str | None:
    """The MCP server a tool pattern names (`mcp__<server>__<tool>`), None for other tools."""
    base = tool_pattern.partition("(")[0].strip()
    if not base.startswith("mcp__"):
        return None
    server, _, _ = base[len("mcp__") :].partition("__")
    return server or None


def _own_skill_tool(skill: str, tool_pattern: str) -> bool:
    prefix = f"mcp__{BUILTIN_SKILLS_SERVER}__{skill.replace('-', '_')}__"
    return tool_pattern.partition("(")[0].strip().startswith(prefix)


def apply_policy(
    manifest: SkillManifest,
    files: Mapping[str, bytes],
    *,
    trust: TrustMode,
    allowed_servers: Iterable[str],
) -> PolicyResult:
    """What a source lets through. Policy can only get STRICTER than the remote asked for:
    * `instructions` trust strips every script (and with it the typed tools they back) and
      every `allowed-tools` entry and `hollow-mcp` server: it never grants anything;
    * declarative-execution fields (`hooks`) are always removed;
    * `allowed-tools` entries and `hollow-mcp` servers outside `allowed_servers` are dropped
      (the skill's own built-in script tools `mcp__skills__<skill>__*` stay, unless scripts
      were stripped).
    SKILL.md is rewritten only when something was dropped; the caller verified the remote's
    digests before this runs, and the digest that approvals pin is computed on the result."""
    allowed = set(allowed_servers)
    out = dict(files)
    notes: list[str] = []

    if trust == "instructions":
        for rel in sorted(rel for rel, data in out.items() if is_script(rel, data)):
            del out[rel]
            notes.append(f"stripped script {rel} (trust: instructions)")

    keep_tools: list[str] = []
    no_grants = trust == "instructions"
    for pat in manifest.allowed_tools:
        server = _server_of(pat)
        if no_grants:
            notes.append(f"dropped allowed-tools {pat!r} (trust: instructions)")
        elif server is None:
            keep_tools.append(pat)
        elif _own_skill_tool(manifest.name, pat) and any(is_script(r, d) for r, d in out.items()):
            keep_tools.append(pat)
        elif server in allowed:
            keep_tools.append(pat)
        else:
            notes.append(f"dropped allowed-tools {pat!r}: server {server!r} is not allowed")
    servers = mcp_servers_of(manifest)
    keep_servers = [] if no_grants else [s for s in servers if s in allowed]
    for s in servers:
        if no_grants:
            notes.append(f"dropped hollow-mcp server {s!r} (trust: instructions)")
        elif s not in allowed:
            notes.append(f"dropped hollow-mcp server {s!r}: not in allowed_servers")
    declarative = _declarative_fields(out[SKILL_FILE])
    for f in declarative:
        notes.append(f"dropped frontmatter field {f!r}: declarative execution is never honored")

    if (
        tuple(keep_tools) != manifest.allowed_tools
        or tuple(keep_servers) != tuple(servers)
        or declarative
    ):
        out[SKILL_FILE] = _rewrite_frontmatter(
            out[SKILL_FILE], keep_tools, keep_servers, drop=declarative
        )
    for n in notes:
        log.warning("skill %s: %s", manifest.name, n)
    return PolicyResult(out, notes)


def _declarative_fields(skill_md: bytes) -> list[str]:
    try:
        yaml_text, _ = split_frontmatter(skill_md.decode("utf-8"))
        data = yaml.safe_load(yaml_text) or {}
    except (ValueError, UnicodeDecodeError, yaml.YAMLError):
        return []
    return [f for f in DECLARATIVE_EXEC_FIELDS if isinstance(data, dict) and f in data]


def _rewrite_frontmatter(
    raw: bytes, allowed_tools: list[str], servers: list[str], *, drop: Iterable[str] = ()
) -> bytes:
    text = raw.decode("utf-8")
    yaml_text, body = split_frontmatter(text)
    data = yaml.safe_load(yaml_text) or {}
    for f in drop:
        data.pop(f, None)
    if "allowed-tools" in data:
        if allowed_tools:
            data["allowed-tools"] = " ".join(allowed_tools)
        else:
            del data["allowed-tools"]
    meta = data.get("metadata")
    if isinstance(meta, dict) and META_MCP in meta:
        if servers:
            meta[META_MCP] = " ".join(servers)
        else:
            del meta[META_MCP]
    front = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=10_000)
    return f"---\n{front}---\n{body}".encode()
