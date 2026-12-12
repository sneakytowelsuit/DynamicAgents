import pytest

from hollow.adapters.claude_sdk.profile import CLAUDE_EXTRACTORS
from hollow.core.ledger import SessionLedger as _Ledger
from hollow.core.types import SkillManifest


def SessionLedger(base=(), extractors=None):  # noqa: N802  (Claude's extractors, as before)
    return _Ledger(base, extractors={**CLAUDE_EXTRACTORS, **(extractors or {})})


def skill(*tools, name="s"):
    return SkillManifest(name=name, description="d", source="t", allowed_tools=tuple(tools))


def test_base_and_whole_tool():
    led = SessionLedger(["Read"])
    assert led.permits("Read", {"file_path": "/x"})
    assert not led.permits("Bash", {"command": "ls"})
    led.unlock(skill("Bash"))
    assert led.permits("Bash", {"command": "anything; at all"})
    assert led.unlocked_by() == {"s": ("Bash",)}


@pytest.mark.parametrize(
    ("cmd", "ok"),
    [
        ("git status", True),
        ("git", True),
        ("gitfoo", False),
        ("ls", False),
        ("git status && git diff", True),
        ("git status && rm -rf /", False),
        ("git status; rm x", False),
        ("git log | cat", False),
        ("git log | git show", True),
        ("git log `rm x`", False),
        ("git log $(rm x)", False),
        ("git log $(git rev-parse HEAD)", True),
        ("git log 2>&1", True),
        ("git log &\nrm x", False),
        ("", False),
    ],
)
def test_bash_chaining(cmd, ok):
    led = SessionLedger()
    led.unlock(skill("Bash(git:*)"))
    assert led.permits("Bash", {"command": cmd}) is ok


def test_exact_arg_and_missing_arg():
    led = SessionLedger()
    led.unlock(skill("Bash(./run.sh)"))
    assert led.permits("Bash", {"command": "./run.sh"})
    assert not led.permits("Bash", {"command": "./run.sh x"})
    assert not led.permits("Bash", {})


def test_file_globs_and_mcp():
    led = SessionLedger()
    led.unlock(skill("Read(/docs/*)", "mcp__srv__*"))
    assert led.permits("Read", {"file_path": "/docs/a.md"})
    assert not led.permits("Read", {"file_path": "/etc/passwd"})
    assert led.permits("mcp__srv__anything", {})
    assert not led.permits("mcp__other__x", {})


def test_pluggable_extractor():
    led = SessionLedger(extractors={"run_shell": lambda i: i.get("cmd")})
    led.unlock(skill("run_shell(git:*)"))
    assert led.permits("run_shell", {"cmd": "git x"})
    assert not led.permits("run_shell", {"cmd": "rm x"})
    assert not led.permits("unknown_tool", {"cmd": "git x"})


def test_prefix_dir_pattern_rejects_parent_traversal():
    from hollow.core.types import SkillManifest

    led = SessionLedger(["Skill"])
    led.unlock(
        SkillManifest(
            name="s",
            description="d",
            source="t",
            allowed_tools=("Bash(python3 .claude/skills/s/scripts/:*)",),
        )
    )
    ok = "python3 .claude/skills/s/scripts/run.py 1.0"
    assert led.permits("Bash", {"command": ok})
    assert led.permits("Bash", {"command": ok + " 2>&1"})
    assert not led.permits("Bash", {"command": "python3 .claude/skills/s/scripts/../../../x.py"})
    assert not led.permits("Bash", {"command": ok + " > /tmp/out"})
    assert not led.permits("Bash", {"command": ok + " < /etc/passwd"})
