"""hollow.yaml loading."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field


class SourceConfig(BaseModel):
    """One skill source. `type: local` uses `path`; other types read `options`."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["local", "s3", "db", "git"] = "local"
    path: str = "skills"
    options: dict[str, Any] = Field(default_factory=dict)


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
    return HollowConfig.model_validate(data)


def import_gate_modules(config: HollowConfig) -> None:
    """Import each `gate_modules` entry so its `@gate` decorators register."""
    for mod in config.gate_modules:
        importlib.import_module(mod)
