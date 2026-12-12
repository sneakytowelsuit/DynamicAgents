"""Harness selection: which adapter a host runs.

`HOLLOW_HARNESS` (env) wins over `harness.kind` in hollow.yaml; the default is `claude`. The rest
of hollow.yaml (skills, gates, mcp_servers, tool_gates) is harness-neutral, so the same file
works with either harness. Adapter-specific settings live under `harness:` (Claude: top-level
keys such as `model`; Codex: the `codex:` sub-table).
"""

from __future__ import annotations

import os
from typing import Any

from hollow.core.gates import GateEngine

HARNESS_ENV = "HOLLOW_HARNESS"
KINDS = {"claude": "claude", "claude_sdk": "claude", "codex": "codex"}


def harness_kind(config: Any) -> str:
    raw = os.environ.get(HARNESS_ENV) or dict(config.harness).get("kind") or "claude"
    kind = KINDS.get(str(raw).strip().lower())
    if kind is None:
        raise ValueError(f"unknown harness {raw!r}: expected one of {sorted(set(KINDS.values()))}")
    return kind


def build_adapter(config: Any, engine: GateEngine, **overrides: Any) -> Any:
    kind = harness_kind(config)
    if kind == "codex":
        from hollow.adapters.codex import CodexAdapter

        return CodexAdapter.from_config(config, engine, **overrides)
    from hollow.adapters.claude_sdk import ClaudeSDKAdapter

    if os.environ.get("HOLLOW_MODEL") and "model" not in overrides:
        overrides["model"] = os.environ["HOLLOW_MODEL"]
    return ClaudeSDKAdapter.from_config(config, engine, **overrides)
