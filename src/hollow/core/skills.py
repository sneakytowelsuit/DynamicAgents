"""Parse and validate SKILL.md files per the Agent Skills spec.

https://agentskills.io/specification. Hollow's extensions live under the spec's `metadata`
map (see META_* in types.py) so files stay valid for every other client.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import yaml

from hollow.core.types import (
    META_ON_DENY,
    META_REQUIRES,
    META_TOOL_REQUIRES,
    META_TRIGGERS,
    OnDeny,
    SkillManifest,
)

#: `metadata: hollow-mcp: "tickets billing"` lists the gateway servers a skill needs (names, space
#: or comma separated). Read it with `mcp_servers_of`; SkillManifest has no field for it.
META_MCP = "hollow-mcp"
SKILL_FILE = "SKILL.md"
MAX_NAME = 64
MAX_DESCRIPTION = 1024
MAX_COMPATIBILITY = 500
KNOWN_KEYS = frozenset(
    {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
)

_NAME_CHARS = re.compile(r"[a-z0-9-]+")
# `Bash(git commit:*)` must stay one token even though it contains a space.
_TOOL_TOKEN = re.compile(r"[^\s(]+(?:\([^)]*\))?")


class SkillParseError(ValueError):
    """Raised in strict mode. `problems` lists every validation error found."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass
class ParsedSkill:
    """Result of parsing one SKILL.md. `manifest` is None when name/description are unusable."""

    manifest: SkillManifest | None
    body: str = ""
    problems: list[str] = field(default_factory=list)  # spec violations
    warnings: list[str] = field(default_factory=list)  # tolerated oddities (unknown keys)

    @property
    def ok(self) -> bool:
        return self.manifest is not None and not self.problems


def validate_skill_name(name: str) -> list[str]:
    """Spec rules for `name` (parent-directory match is checked separately)."""
    problems: list[str] = []
    if not name:
        return ["name must not be empty"]
    if len(name) > MAX_NAME:
        problems.append(f"name is {len(name)} chars; max is {MAX_NAME}")
    if not _NAME_CHARS.fullmatch(name):
        problems.append(f"name {name!r} may only contain lowercase a-z, 0-9 and hyphens")
    if name.startswith("-") or name.endswith("-"):
        problems.append(f"name {name!r} must not start or end with a hyphen")
    if "--" in name:
        problems.append(f"name {name!r} must not contain consecutive hyphens")
    return problems


def split_frontmatter(text: str) -> tuple[str, str]:
    """Return (yaml_text, body). Raises ValueError if there is no frontmatter block."""
    text = text.lstrip("﻿")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise ValueError("SKILL.md must start with a '---' YAML frontmatter block")
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "".join(lines[1:i]), "".join(lines[i + 1 :])
    raise ValueError("frontmatter is not closed with a '---' line")


def split_allowed_tools(value: str) -> tuple[str, ...]:
    return tuple(_TOOL_TOKEN.findall(value))


def parse_skill_md(
    text: str, *, dir_name: str | None = None, source: str = "local", strict: bool = False
) -> ParsedSkill:
    """Parse SKILL.md text. Never raises on bad content unless `strict` (then SkillParseError).

    `dir_name`, when given, must equal the skill `name` (spec requirement).
    """
    result = _parse(text, dir_name, source)
    if strict and (result.problems or result.manifest is None):
        raise SkillParseError(result.problems)
    return result


def validate(text: str, *, dir_name: str | None = None) -> list[str]:
    """All problems found in a SKILL.md, empty if valid."""
    return parse_skill_md(text, dir_name=dir_name).problems


def _parse(text: str, dir_name: str | None, source: str) -> ParsedSkill:
    out = ParsedSkill(manifest=None)
    try:
        raw_yaml, out.body = split_frontmatter(text)
    except ValueError as e:
        out.problems.append(str(e))
        return out
    try:
        data = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as e:
        out.problems.append(f"frontmatter is not valid YAML: {str(e).splitlines()[0]}")
        return out
    if not isinstance(data, dict):
        out.problems.append("frontmatter must be a YAML mapping")
        return out

    for key in data:
        if key not in KNOWN_KEYS:
            out.warnings.append(f"unknown frontmatter key {key!r} ignored")

    name = _req_str(data, "name", out.problems)
    description = _req_str(data, "description", out.problems)
    if name is not None:
        out.problems.extend(validate_skill_name(name))
        if dir_name is not None and name != dir_name:
            out.problems.append(f"name {name!r} must match parent directory {dir_name!r}")
    if description is not None:
        if not description.strip():
            out.problems.append("description must not be empty")
        elif len(description) > MAX_DESCRIPTION:
            n = len(description)
            out.problems.append(f"description is {n} chars; max is {MAX_DESCRIPTION}")

    license_ = _opt_str(data, "license", out.problems)
    compat = _opt_str(data, "compatibility", out.problems)
    if compat is not None and len(compat) > MAX_COMPATIBILITY:
        out.problems.append(f"compatibility is {len(compat)} chars; max is {MAX_COMPATIBILITY}")
    allowed = _opt_str(data, "allowed-tools", out.problems)
    metadata = _metadata(data.get("metadata"), out.problems)

    requires = tuple(metadata.get(META_REQUIRES, "").split())
    on_deny: OnDeny | None = None
    if META_ON_DENY in metadata:
        try:
            on_deny = OnDeny(metadata[META_ON_DENY].strip().lower())
        except ValueError:
            out.problems.append(
                f"metadata.{META_ON_DENY} must be deny|halt|ask, got {metadata[META_ON_DENY]!r}"
            )
    triggers = metadata.get(META_TRIGGERS) or None
    if triggers is not None:
        try:
            re.compile(triggers)
        except re.error as e:
            out.problems.append(f"metadata.{META_TRIGGERS} is not a valid regex: {e}")

    tool_requires = parse_tool_requires(metadata.get(META_TOOL_REQUIRES, ""), out.problems)

    if name is not None and description is not None:
        out.manifest = SkillManifest(
            name=name,
            description=description,
            source=source,
            license=license_,
            compatibility=compat,
            metadata=metadata,
            allowed_tools=split_allowed_tools(allowed) if allowed else (),
            requires=requires,
            on_deny=on_deny,
            triggers=triggers,
            tool_requires=tool_requires,
        )
    return out


def parse_tool_requires(raw: str, problems: list[str]) -> dict[str, tuple[str, ...]]:
    """`"<tool>=<gate>[,<gate>] ..."` -> {tool: (gate, ...)}. A tool named twice merges (union).
    Malformed entries are reported and skipped; the tool then simply has no skill-added gates
    (the operator's still apply). Unknown gate NAMES are not checked here: the engine fails
    closed on them when the tool is called."""
    out: dict[str, list[str]] = {}
    for token in raw.split():
        tool, sep, gates = token.partition("=")
        names = [g for g in gates.split(",") if g]
        if not sep or not tool or not names:
            problems.append(
                f"metadata.{META_TOOL_REQUIRES}: {token!r} must look like <tool>=<gate>[,<gate>]"
            )
            continue
        merged = out.setdefault(tool, [])
        merged.extend(g for g in names if g not in merged)
    return {t: tuple(g) for t, g in out.items()}


def _req_str(data: Mapping[str, Any], key: str, problems: list[str]) -> str | None:
    if key not in data or data[key] is None:
        problems.append(f"missing required field {key!r}")
        return None
    if not isinstance(data[key], str):
        problems.append(f"{key!r} must be a string")
        return None
    return data[key]


def _opt_str(data: Mapping[str, Any], key: str, problems: list[str]) -> str | None:
    if key not in data or data[key] is None:
        return None
    if not isinstance(data[key], str):
        problems.append(f"{key!r} must be a string")
        return None
    return data[key]


def _metadata(value: Any, problems: list[str]) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        problems.append("'metadata' must be a mapping of string to string")
        return {}
    out: dict[str, str] = {}
    for k, v in value.items():
        if not isinstance(k, str) or not isinstance(v, str):
            problems.append(f"metadata entry {k!r} must map a string to a string (quote the value)")
            continue
        out[k] = v
    return out


def mcp_servers_of(manifest: SkillManifest) -> tuple[str, ...]:
    """Names in the skill's `hollow-mcp` metadata (order kept, duplicates dropped)."""
    raw = manifest.metadata.get(META_MCP, "")
    return tuple(dict.fromkeys(n for n in re.split(r"[\s,]+", raw) if n))
