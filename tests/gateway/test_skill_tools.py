"""Built-in `skills` server: typed tools from skills/<skill>/scripts/<name>.tool.json."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

from hollow.core.skills import parse_skill_md
from hollow.gateway import discover, tool_name
from hollow.gateway import skilltools as st

from .conftest import skill
from .test_gateway import text_of

REPO = Path(__file__).resolve().parents[2]
RN = skill("release-notes", "mcp__skills__release_notes__format_notes")


def install(rig, name: str, scripts: dict[str, str], tools: dict[str, dict]) -> None:
    d = rig.sessions.handle.skills_dir / name / "scripts"
    d.mkdir(parents=True)
    for fn, body in scripts.items():
        (d / fn).write_text(body)
    for base, spec in tools.items():
        (d / f"{base}.tool.json").write_text(json.dumps(spec))


def test_name_mapping():
    assert tool_name("release-notes", "format_notes") == "release_notes__format_notes"


def test_real_release_notes_skill_is_typed_tool_only(tmp_path):
    shutil.copytree(REPO / "skills", tmp_path / "skills")
    tools = discover(tmp_path / "skills")
    assert set(tools) == {
        "release_notes__format_notes",
        "release_notes__run_tests",  # demo tools for the Dogwood release gate
        "release_notes__publish_notes",
    }
    manifest = parse_skill_md((REPO / "skills/release-notes/SKILL.md").read_text()).manifest
    assert manifest.allowed_tools == (
        "mcp__skills__release_notes__format_notes",
        "mcp__skills__release_notes__run_tests",
        "mcp__skills__release_notes__publish_notes",
        "Read",
    )
    assert not any(t.startswith("Bash") for t in manifest.allowed_tools)


async def test_list_and_run_release_notes(make_rig):
    rig = make_rig(visible=[RN], loaded=[RN])
    shutil.copytree(REPO / "skills/release-notes", rig.sessions.handle.skills_dir / "release-notes")
    async with rig.client("/mcp/skills") as c:
        tools = (await c.list_tools()).tools
        assert [t.name for t in tools] == ["release_notes__format_notes", "load_skill"]
        assert "version" in tools[0].input_schema["properties"]
        res = await c.call_tool(
            "release_notes__format_notes",
            {"version": "1.2.0", "changes": ["feat: add X", "fix: repair Y"]},
        )
    out = text_of(res)
    assert (
        not res.is_error and out.startswith("## 1.2.0") and "- add X" in out and "### Fixes" in out
    )
    (rec,) = await rig.audit.query(session_id="s1")
    assert (rec.server, rec.tool, rec.outcome, rec.skill) == (
        "skills", "release_notes__format_notes", "allowed", "release-notes"
    )  # fmt: skip
    assert rec.identity_mode is None


async def test_invalid_args_rejected(make_rig):
    rig = make_rig(visible=[RN], loaded=[RN])
    shutil.copytree(REPO / "skills/release-notes", rig.sessions.handle.skills_dir / "release-notes")
    async with rig.client("/mcp/skills") as c:
        res = await c.call_tool("release_notes__format_notes", {"version": 3})
    assert res.is_error and "invalid arguments" in text_of(res)


async def test_unloaded_skill_tool_denied(make_rig):
    S = skill("release-notes", "mcp__skills__release_notes__format_notes")
    rig = make_rig(visible=[S], loaded=[])
    shutil.copytree(REPO / "skills/release-notes", rig.sessions.handle.skills_dir / "release-notes")
    async with rig.client("/mcp/skills") as c:
        # listed (a visible skill names it)...
        assert len((await c.list_tools()).tools) == 2  # the script tool + load_skill
        # ...but not callable until the skill loads (ledger)
        res = await c.call_tool("release_notes__format_notes", {"version": "1", "changes": []})
    assert res.is_error and "Load skill 'release-notes' first (load_skill)" in text_of(res)


async def test_timeout_and_scrubbed_env(make_rig, monkeypatch):
    monkeypatch.setenv("SECRET_FROM_PARENT", "leak")
    S = skill("probe", "mcp__skills__probe__slow", "mcp__skills__probe__env")
    rig = make_rig(visible=[S], loaded=[S])
    install(
        rig,
        "probe",
        {
            "slow.py": "import time\ntime.sleep(30)\n",
            "env.py": (
                "import os, sys\nprint(os.getcwd())\n"
                "print(os.environ.get('SECRET_FROM_PARENT', 'absent'))\nprint(sys.stdin.read())\n"
            ),
        },
        {
            "slow": {"description": "sleeps", "timeout_s": 0.5},
            "env": {"description": "env", "stdin": "{note}",
                    "input_schema": {"type": "object", "properties": {"note": {"type": "string"}}}},
        },
    )  # fmt: skip
    async with rig.client("/mcp/skills") as c:
        slow = await c.call_tool("probe__slow", {})
        env = await c.call_tool("probe__env", {"note": "hello"})
    assert slow.is_error and "timed out after 0.5s" in text_of(slow)
    lines = text_of(env).split("\n")
    assert lines[0] == str(rig.sessions.handle.workspace)  # cwd = session workspace
    assert lines[1] == "absent" and lines[2] == "hello"  # scrubbed env; stdin template
    recs = {r.tool: r for r in await rig.audit.query(session_id="s1")}
    assert recs["probe__slow"].outcome == "error" and recs["probe__env"].outcome == "allowed"


def test_argv_template_drops_missing_optionals():
    t = st.SkillTool("a__b", "a", Path("x.py"), "d", {}, argv=("--v", "{v}", "{opt}", "pre-{v}"))
    assert st.build_argv(t, {"v": "1"}) == ["--v", "1", "pre-1"]
    assert st.build_argv(t, {"v": ["a", "b"], "opt": "o"}) == ["--v", "a\nb", "o", "pre-a\nb"]
    assert sys.executable  # run() uses the interpreter, never a shell


async def test_run_with_relative_paths(tmp_path, monkeypatch):
    """Containers use a RELATIVE workspace root (.state/sessions). Script and cwd must not be
    resolved twice (regression from the container E2E)."""
    from hollow.gateway.skilltools import run

    monkeypatch.chdir(tmp_path)
    ws = Path(".state/sessions/s1")
    skills = ws / ".claude/skills"
    shutil.copytree(REPO / "skills/release-notes", skills / "release-notes")
    tool = discover(skills)["release_notes__format_notes"]
    assert not tool.script.is_absolute()
    res = await run(tool, {"version": "2.0.0", "changes": ["feat: add Z"]}, ws)
    assert "## 2.0.0" in res.output and "- add Z" in res.output, res
