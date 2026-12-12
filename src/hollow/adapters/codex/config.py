"""Codex configuration hollow generates for its own `CODEX_HOME`.

Nothing here reads or writes auth material. The ChatGPT/Codex login lives in `CODEX_HOME` (put
there by `codex login`) and only Codex touches it. This module writes `config.toml` (no secrets:
the gateway capability token reaches Codex through an environment variable named by
`bearer_token_env_var`) and builds the app-server command line and child environment.

What the config pins down, because gating through the gateway only works if Codex has no other
way to get capabilities:

* native skills off: bundled skills disabled, plugins / apps / skill search features off, and the
  app-server child runs with a private HOME so `~/.agents/skills` is not scanned. The adapter
  also lists skills at the start of every turn and refuses to run when any is enabled.
* the shell tool and every other built-in off by default (`shell = "read-only"` turns the shell
  back on, inside Codex's read-only sandbox and behind hollow's approval answers).
* approvals routed to the client (`on-request`), so hollow answers them.
* no web search, no image/browser/computer-use tools, no sub-agents.
* shell children inherit only a core environment (never the gateway token).
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TOKEN_ENV = "HOLLOW_GATEWAY_TOKEN"  # name of the env var Codex reads the gateway token from
MCP_APPROVAL_MODE = "approve"  # the gateway is the enforcement point for its own tools

#: features switched off for every hollow session (names from `codex features list`)
DISABLED_FEATURES = (
    "plugins",
    "apps",
    "skill_search",
    "skill_mcp_dependency_install",
    "multi_agent",
    "image_generation",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "memories",
    "goals",
    "tool_suggest",
    "sleep_tool",
    "view_image",
    "in_app_browser",
)
#: additionally disabled unless the shell is enabled
SHELL_FEATURES = ("shell_tool", "unified_exec", "unified_exec_tty")


@dataclass(frozen=True)
class CodexSettings:
    codex_home: Path
    bin: str = "codex"
    model: str | None = None
    #: "off" (no shell tool at all) | "read-only" (shell in Codex's read-only sandbox, each
    #: command gated by hollow)
    shell: str = "off"
    base_instructions: str | None = None
    extra_config: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.shell not in ("off", "read-only"):
            raise ValueError("harness.codex.shell must be 'off' or 'read-only'")

    @property
    def home_dir(self) -> Path:
        """The app-server child's HOME: private, so no user skill roots or dotfiles are seen."""
        return self.codex_home / "home"

    def resolve_bin(self) -> str:
        return os.environ.get("HOLLOW_CODEX_BIN") or shutil.which(self.bin) or self.bin


def toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v)  # JSON strings are valid TOML basic strings
    if isinstance(v, list | tuple):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    if isinstance(v, Mapping):
        return "{" + ", ".join(f"{_key(k)} = {toml_value(x)}" for k, x in v.items()) + "}"
    raise TypeError(f"cannot render {type(v).__name__} as TOML")


def _key(k: str) -> str:
    return k if k.replace("_", "").replace("-", "").isalnum() else json.dumps(k)


def render_toml(tree: Mapping[str, Any]) -> str:
    """Render a nested mapping: scalars first, then one `[table]` per nested mapping."""
    lines: list[str] = []

    def table(prefix: tuple[str, ...], node: Mapping[str, Any]) -> None:
        scalars = {k: v for k, v in node.items() if not isinstance(v, Mapping)}
        tables = {k: v for k, v in node.items() if isinstance(v, Mapping)}
        if prefix and scalars:
            lines.append("[" + ".".join(_key(p) for p in prefix) + "]")
        for k, v in scalars.items():
            lines.append(f"{_key(k)} = {toml_value(v)}")
        if scalars:
            lines.append("")
        for k, v in tables.items():
            table((*prefix, k), v)

    table((), tree)
    return "\n".join(lines).rstrip() + "\n"


def enforced_tree(settings: CodexSettings) -> dict[str, Any]:
    """Settings hollow insists on: also passed as `-c` overrides, so editing config.toml (or a
    stray project config) cannot loosen them."""
    features = {f: False for f in DISABLED_FEATURES}
    if settings.shell == "off":
        features.update({f: False for f in SHELL_FEATURES})
    tree: dict[str, Any] = {
        "approval_policy": "on-request",
        "sandbox_mode": "read-only",
        "web_search": "disabled",
        "features": features,
        "skills": {"bundled": {"enabled": False}},
        "shell_environment_policy": {"inherit": "core"},
    }
    if settings.model:
        tree["model"] = settings.model
    for k, v in settings.extra_config.items():
        tree[k] = v
    return tree


def mcp_servers_tree(base_url: str, servers: Sequence[str]) -> dict[str, Any]:
    """One streamable-HTTP MCP server per gateway endpoint; the bearer token comes from the
    child's environment (`TOKEN_ENV`), never from a file."""
    return {
        name: {
            "url": f"{base_url.rstrip('/')}/mcp/{name}",
            "bearer_token_env_var": TOKEN_ENV,
            "default_tools_approval_mode": MCP_APPROVAL_MODE,
        }
        for name in servers
    }


def config_toml(settings: CodexSettings, base_url: str, servers: Sequence[str]) -> str:
    tree = {
        **enforced_tree(settings),
        "mcp_servers": mcp_servers_tree(base_url, servers),
    }
    header = "# Generated by hollow at startup. Do not edit; do not put secrets here.\n"
    return header + render_toml(tree)


def write_config(settings: CodexSettings, base_url: str, servers: Sequence[str]) -> Path:
    """Write `<codex_home>/config.toml` (mode 600) when its content changed. Atomic."""
    home = settings.codex_home
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    settings.home_dir.mkdir(exist_ok=True, mode=0o700)
    path = home / "config.toml"
    text = config_toml(settings, base_url, servers)
    try:
        if path.read_text() == text:
            return path
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=home, prefix=".config.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def _flatten(prefix: str, node: Mapping[str, Any]) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    for k, v in node.items():
        key = f"{prefix}.{_key(k)}" if prefix else _key(k)
        if isinstance(v, Mapping):
            out.extend(_flatten(key, v))
        else:
            out.append((key, v))
    return out


def app_server_argv(settings: CodexSettings) -> list[str]:
    argv = [settings.resolve_bin(), "app-server"]
    for key, value in _flatten("", enforced_tree(settings)):
        argv += ["-c", f"{key}={toml_value(value)}"]
    return argv


#: environment variables the app-server child inherits. Everything else (including the user's
#: own OPENAI_* / CODEX_* variables and hollow's secrets) is dropped.
_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TZ", "TMPDIR", "SSL_CERT_FILE", "NIX_SSL_CERT_FILE")


def app_server_env(
    settings: CodexSettings, gateway_token: str | None, base: Mapping[str, str] | None = None
) -> dict[str, str]:
    src = os.environ if base is None else base
    env = {k: src[k] for k in _PASSTHROUGH if k in src}
    env["CODEX_HOME"] = str(settings.codex_home)
    env["HOME"] = str(settings.home_dir)
    if gateway_token:
        env[TOKEN_ENV] = gateway_token
    return env
