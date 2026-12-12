"""Built-in `skills` MCP server: typed tools from skill scripts.

A skill declares a tool by shipping `scripts/<name>.tool.json` next to `scripts/<name>.py`:

    {"description": "...",
     "input_schema": {"type": "object", "properties": {...}, "required": [...]},
     "argv": ["{version}"],            # optional: argv template (placeholders: {param})
     "stdin": "{changes}",             # optional: stdin template; list values join with "\\n"
     "timeout_s": 30}                  # optional (capped at MAX_TIMEOUT_S)

A placeholder-only argv item whose parameter is absent is dropped; otherwise placeholders
are replaced textually (lists join with newlines, other non-strings become JSON). Nothing goes
through a shell. The tool is named `<skill>__<script>` (hyphens become underscores), so the
harness sees `mcp__skills__<skill>__<script>`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hollow.gateway.sandbox import NoSandbox, ScriptSandbox

log = logging.getLogger(__name__)

SERVER_NAME = "skills"
TOOL_SUFFIX = ".tool.json"
DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 120.0
MAX_OUTPUT = 64 * 1024
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_WHOLE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def tool_name(skill: str, script: str) -> str:
    return f"{skill}__{script}".replace("-", "_")


@dataclass(frozen=True)
class SkillTool:
    name: str  # as listed: <skill>__<script>
    skill: str
    script: Path
    description: str
    input_schema: Mapping[str, Any]
    argv: tuple[str, ...] = ()
    stdin: str | None = None
    timeout_s: float = DEFAULT_TIMEOUT_S


def discover(skills_dir: Path, skills: list[str] | None = None) -> dict[str, SkillTool]:
    """Tools of the given skills (None: every skill directory) under `skills_dir`."""
    out: dict[str, SkillTool] = {}
    if not skills_dir.is_dir():
        return out
    names = skills if skills is not None else sorted(p.name for p in skills_dir.iterdir())
    for skill in names:
        scripts = skills_dir / skill / "scripts"
        if not scripts.is_dir():
            continue
        for spec in sorted(scripts.glob(f"*{TOOL_SUFFIX}")):
            base = spec.name[: -len(TOOL_SUFFIX)]
            script = next(
                (
                    scripts / f"{base}{ext}"
                    for ext in (".py", ".sh")
                    if (scripts / f"{base}{ext}").is_file()
                ),
                None,
            )
            if script is None:
                log.warning("skill %s: %s has no matching script", skill, spec.name)
                continue
            try:
                d = json.loads(spec.read_text())
                schema = d.get("input_schema") or {"type": "object", "properties": {}}
                tool = SkillTool(
                    name=tool_name(skill, base),
                    skill=skill,
                    script=script,
                    description=str(d.get("description") or f"{skill}: {base}"),
                    input_schema=schema,
                    argv=tuple(str(a) for a in d.get("argv") or ()),
                    stdin=d.get("stdin"),
                    timeout_s=min(float(d.get("timeout_s", DEFAULT_TIMEOUT_S)), MAX_TIMEOUT_S),
                )
            except (ValueError, TypeError, OSError) as e:
                log.warning("skill %s: bad %s: %s", skill, spec.name, e)
                continue
            out[tool.name] = tool
    return out


def _text(v: Any) -> str:
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return "\n".join(_text(x) for x in v)
    return json.dumps(v)


def render(template: str, args: Mapping[str, Any]) -> str:
    return _PLACEHOLDER.sub(lambda m: _text(args.get(m.group(1), "")), template)


def build_argv(tool: SkillTool, args: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for item in tool.argv:
        m = _WHOLE.fullmatch(item)
        if m and m.group(1) not in args:
            continue
        out.append(render(item, args))
    return out


def validate_args(tool: SkillTool, args: Mapping[str, Any]) -> str | None:
    """None when valid, else a message."""
    try:
        import jsonschema
    except ImportError:  # pragma: no cover
        return None
    try:
        jsonschema.validate(dict(args), dict(tool.input_schema))
    except jsonschema.ValidationError as e:
        return e.message
    except jsonschema.SchemaError as e:
        return f"tool schema is invalid: {e.message}"
    return None


def scrubbed_env(workspace: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(workspace),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "TZ": "UTC",
    }


@dataclass(frozen=True)
class RunResult:
    ok: bool
    output: str
    exit_code: int | None = None
    timed_out: bool = False


async def run(
    tool: SkillTool,
    args: Mapping[str, Any],
    workspace: Path,
    sandbox: ScriptSandbox | None = None,
) -> RunResult:
    """Run the script: no shell, scrubbed env, timeout, capped output. Without a sandbox it runs
    in the session workspace with the gateway's uid and files; with one (`bwrap`) it sees only
    its own skill directory and a private /tmp (hollow.gateway.sandbox)."""
    # Resolve against the process cwd BEFORE switching cwd to the workspace; relative paths
    # would otherwise be resolved twice.
    workspace = await asyncio.to_thread(workspace.resolve)
    script = await asyncio.to_thread(tool.script.resolve)
    cmd = [sys.executable if script.suffix == ".py" else "bash", str(script)]
    cmd += build_argv(tool, args)
    stdin = render(tool.stdin, args).encode() if tool.stdin is not None else None
    launch = (sandbox or NoSandbox()).wrap(
        cmd, skill_dir=script.parent.parent, env=scrubbed_env(workspace), workspace=workspace
    )
    proc = await asyncio.create_subprocess_exec(
        *launch.argv,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=launch.cwd,
        env=launch.env,
        start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(stdin), tool.timeout_s)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, 9)
        await proc.wait()
        return RunResult(False, f"timed out after {tool.timeout_s:g}s", None, True)
    text = out[:MAX_OUTPUT].decode(errors="replace")
    if len(out) > MAX_OUTPUT:
        text += "\n[output truncated]"
    return RunResult(proc.returncode == 0, text, proc.returncode)
