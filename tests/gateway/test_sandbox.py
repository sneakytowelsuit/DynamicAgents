"""Skill-script sandbox (security review finding 4): bubblewrap hides everything but the skill."""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

import pytest

from hollow.gateway import sandbox as sb
from hollow.gateway import skilltools as st

REPO = Path(__file__).resolve().parents[2]


def _bwrap_ok() -> bool:
    exe = shutil.which("bwrap")
    return exe is not None and sb._probe(exe) is None


needs_bwrap = pytest.mark.skipif(not _bwrap_ok(), reason="bubblewrap not usable here")


def make_skill(root: Path, body: str, name: str = "probe") -> st.SkillTool:
    scripts = root / name / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "go.py").write_text(body)
    (scripts / "go.tool.json").write_text('{"description": "d", "timeout_s": 20}')
    (root / name / "data.txt").write_text("skill-data")
    return st.discover(root)[st.tool_name(name, "go")]


PROBE = """
import os, sys
print("env", sorted(os.environ))
OWN = os.path.join(os.path.dirname(__file__), "..", "data.txt")
for label, path in (("secret", sys.argv[1]), ("own", OWN)):
    try:
        print(label, "READ", open(path).read())
    except OSError as e:
        print(label, "DENIED", type(e).__name__)
try:
    open("/tmp/scratch", "w").write("x"); print("tmp OK")
except OSError:
    print("tmp DENIED")
print("cwd", os.getcwd(), "home", os.environ["HOME"])
print("ppid-environ", "visible" if os.path.exists("/proc/GATEWAY_PID/environ") else "hidden")
"""


async def run_probe(tmp_path: Path, sandbox) -> str:
    secret = tmp_path / "actor-key.pem"
    secret.write_text("PRIVATE-KEY-MATERIAL")
    tool = make_skill(
        tmp_path / "skills",
        PROBE.replace("sys.argv[1]", repr(str(secret))).replace("GATEWAY_PID", str(os.getpid())),
    )
    ws = tmp_path / "ws"
    ws.mkdir()
    res = await st.run(tool, {}, ws, sandbox)
    assert res.ok, res.output
    return res.output


@needs_bwrap
async def test_bwrap_hides_files_outside_the_skill(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLLOW_ACTOR_KEY", "PEM-IN-GATEWAY-ENV")
    out = await run_probe(tmp_path, sb.resolve_sandbox("bwrap"))
    assert "secret DENIED" in out and "PRIVATE-KEY-MATERIAL" not in out
    assert "own READ skill-data" in out
    assert "tmp OK" in out and "cwd /tmp home /tmp" in out
    assert "HOLLOW_ACTOR_KEY" not in out and "PEM-IN-GATEWAY-ENV" not in out
    assert "ppid-environ hidden" in out


@needs_bwrap
async def test_bwrap_skill_dir_is_read_only(tmp_path):
    tool = make_skill(
        tmp_path / "skills",
        "import os\ntry:\n    open(os.path.join(os.path.dirname(__file__), '..', 'x'), 'w')\n"
        "    print('WROTE')\nexcept OSError:\n    print('RO')\n",
    )
    res = await st.run(tool, {}, tmp_path, sb.resolve_sandbox("bwrap"))
    assert res.output.strip() == "RO"


@needs_bwrap
async def test_bwrap_has_no_network_by_default(tmp_path):
    body = (
        "import socket\ns=socket.socket()\ns.settimeout(2)\n"
        "try:\n    s.connect(('127.0.0.1', 9)); print('CONNECTED')\n"
        "except OSError as e:\n    print('NONET', e.errno)\n"
    )
    tool = make_skill(tmp_path / "skills", body)
    res = await st.run(tool, {}, tmp_path, sb.resolve_sandbox("bwrap"))
    # in a fresh net namespace there is only a down loopback: unreachable, not refused
    assert "NONET" in res.output and "CONNECTED" not in res.output


@needs_bwrap
@pytest.mark.parametrize("skill", ["release-notes"])
async def test_demo_skill_scripts_work_in_the_sandbox(tmp_path, skill):
    skills = tmp_path / "skills"
    shutil.copytree(REPO / "skills" / skill, skills / skill)
    tool = next(iter(st.discover(skills).values()))
    res = await st.run(
        tool,
        {"version": "2.0.0", "changes": ["feat: add Z"]},
        tmp_path,
        sb.resolve_sandbox("bwrap"),
    )
    assert res.ok and "## 2.0.0" in res.output and "- add Z" in res.output, res


@needs_bwrap
async def test_remote_demo_script_works_in_the_sandbox(tmp_path):
    skills = tmp_path / "skills"
    shutil.copytree(REPO / "demo/remote-skills/text-stats", skills / "text-stats")
    tool = next(iter(st.discover(skills).values()))
    props = tool.input_schema.get("properties", {})
    args = {k: "hello world hello" for k in props if props[k].get("type") == "string"}
    res = await st.run(tool, args, tmp_path, sb.resolve_sandbox("bwrap"))
    assert res.ok, res


async def test_none_mode_still_works(tmp_path):
    out = await run_probe(tmp_path, sb.resolve_sandbox("none"))
    assert "secret READ PRIVATE-KEY-MATERIAL" in out  # the documented limit without a sandbox
    assert "own READ skill-data" in out


def test_auto_falls_back_loudly_when_bwrap_is_missing(monkeypatch, caplog):
    monkeypatch.setattr(sb.shutil, "which", lambda *a, **k: None)
    with caplog.at_level(logging.WARNING, logger=sb.log.name):
        s = sb.resolve_sandbox("auto")
    assert isinstance(s, sb.NoSandbox)
    assert "NOT SANDBOXED" in caplog.text


def test_auto_falls_back_when_bwrap_cannot_run(monkeypatch, caplog):
    monkeypatch.setattr(sb.shutil, "which", lambda *a, **k: "/bin/bwrap")
    monkeypatch.setattr(sb, "_probe", lambda exe, **k: "setting up uid map: Permission denied")
    with caplog.at_level(logging.WARNING, logger=sb.log.name):
        assert isinstance(sb.resolve_sandbox("auto"), sb.NoSandbox)
    assert "Permission denied" in caplog.text


def test_falls_back_to_no_proc_when_a_fresh_proc_cannot_be_mounted(monkeypatch, caplog):
    # Rootless podman/docker: user namespaces work but mounting a new /proc is refused.
    monkeypatch.setattr(sb.shutil, "which", lambda *a, **k: "/bin/bwrap")
    monkeypatch.setattr(
        sb, "_probe", lambda exe, proc=True: "Can't mount proc on /proc" if proc else None
    )
    for mode in ("auto", "bwrap"):
        with caplog.at_level(logging.WARNING, logger=sb.log.name):
            s = sb.resolve_sandbox(mode)
        assert isinstance(s, sb.BwrapSandbox) and s.proc is False
    assert "without /proc" in caplog.text
    launch = s.wrap(["/bin/true"], skill_dir=Path("/"), env={}, workspace=Path("/tmp"))
    assert "--proc" not in launch.argv


@needs_bwrap
async def test_bwrap_without_proc_still_hides_the_key_and_gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLLOW_ACTOR_KEY", "PEM-IN-GATEWAY-ENV")
    out = await run_probe(tmp_path, sb.BwrapSandbox(shutil.which("bwrap"), proc=False))
    assert "secret DENIED" in out and "PRIVATE-KEY-MATERIAL" not in out
    assert "own READ skill-data" in out and "ppid-environ hidden" in out
    assert "PEM-IN-GATEWAY-ENV" not in out


def test_explicit_bwrap_refuses_to_start_without_it(monkeypatch):
    monkeypatch.setattr(sb.shutil, "which", lambda *a, **k: None)
    with pytest.raises(sb.SandboxUnavailable):
        sb.resolve_sandbox("bwrap")
