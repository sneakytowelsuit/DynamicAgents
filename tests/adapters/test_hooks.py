"""Hook logic with a fake engine and a real SessionLedger (no SDK, no network)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hollow.adapters.claude_sdk.adapter import default_ledger as SessionLedger
from hollow.adapters.claude_sdk.adapter import tool_names
from hollow.adapters.claude_sdk.hooks import HookLogic
from hollow.adapters.claude_sdk.session import SessionState
from hollow.core.types import (
    Decision,
    GateOutcome,
    GateResult,
    OnDeny,
    Plan,
    Principal,
    RequestContext,
    SkillManifest,
    Stage,
    Verdict,
)


def manifest(name, allowed=()):
    return SkillManifest(name=name, description="d", source="t", allowed_tools=tuple(allowed))


def decision(verdict, *, halt=False, reason="nope", approval_id=None, skill="s"):
    res = GateResult(verdict, None if verdict is Verdict.ALLOW else reason, approval_id)
    mode = OnDeny.HALT if halt else OnDeny.DENY
    return Decision(Stage.LOAD, skill, verdict, halt, (GateOutcome("g", res, mode),))


class FakeEngine:
    def __init__(self, decisions=None, pre=None):
        self.base_uri = "urn:hollow:problem:"
        self.decisions = decisions or {}
        self.pre = pre
        self.calls = []

    async def evaluate(self, stage, ctx, skill):
        self.calls.append((stage, skill.name))
        return self.decisions.get(skill.name, decision(Verdict.ALLOW, skill=skill.name))

    async def preconditions(self, ctx, names):
        return self.pre or decision(Verdict.ALLOW, skill=None)

    async def evaluate_tool(self, ctx, skill, call):
        self.tool_calls = [*getattr(self, "tool_calls", []), (skill.name if skill else None, call)]
        return decision(Verdict.ALLOW, skill=None)

    async def consume(self, d, ctx):
        return None


def make(tmp_path: Path, skills, engine=None, **kw):
    ctx = RequestContext("sess", "req", Principal("u"), "hi")
    plan = Plan(ctx, False, (), tuple(skills), {}, None, (), kw.pop("notes", ()))
    ws = tmp_path / "ws"
    sd = ws / ".claude" / "skills"
    for s in skills:
        (sd / s.name).mkdir(parents=True)
        (sd / s.name / "SKILL.md").write_text("x")
    st = SessionState("sess", ws, sd, SessionLedger(["Skill", "Read"]))
    st.update_plan(plan)
    engine = engine or FakeEngine()
    return st, HookLogic(st, engine, ledger_factory=SessionLedger, **kw), engine


def pre(name, **inp):
    return {"tool_name": name, "tool_input": inp}


def decided(out):
    h = out["hookSpecificOutput"]
    return h["permissionDecision"], h.get("permissionDecisionReason", "")


def events(st):
    out = []
    while not st.queue.empty():
        out.append(st.queue.get_nowait()[1])
    return out


async def test_skill_allow_unlocks_and_emits(tmp_path):
    rn = manifest("release-notes", ["Bash(python3 scripts/:*)"])
    st, h, _ = make(tmp_path, [rn])
    d, _ = decided(await h.pre_tool_use(pre("Skill", skill="release-notes")))
    assert d == "allow"
    assert "release-notes" in st.loaded
    assert "release-notes" in st.ledger.unlocked_by()
    assert [e.type for e in events(st)] == ["gate", "skill_loaded"]
    # second load does not re-evaluate gates
    d, _ = decided(await h.pre_tool_use(pre("Skill", skill="release-notes")))
    assert d == "allow"


async def test_skill_deny_reason_reaches_model(tmp_path):
    eng = FakeEngine({"w": decision(Verdict.DENY, reason="no network", skill="w")})
    st, h, _ = make(tmp_path, [manifest("w")], eng)
    d, reason = decided(await h.pre_tool_use(pre("Skill", skill="w")))
    assert d == "deny" and "no network" in reason
    assert "w" not in st.loaded
    assert [e.type for e in events(st)] == ["gate"]


async def test_skill_halt_interrupts(tmp_path):
    eng = FakeEngine({"p": decision(Verdict.DENY, halt=True, reason="not oncall", skill="p")})
    st, h, _ = make(tmp_path, [manifest("p")], eng)
    interrupted = asyncio.Event()

    async def interrupt():
        interrupted.set()

    st.interrupt = interrupt
    d, reason = decided(await h.pre_tool_use(pre("Skill", skill="p")))
    assert d == "deny" and "halted" in reason.lower()
    await asyncio.wait_for(interrupted.wait(), 1)
    assert st.halt_reasons == ["not oncall"]
    assert [e.type for e in events(st)] == ["gate", "halted"]


async def test_skill_pending_names_approval(tmp_path):
    eng = FakeEngine(
        {"r": decision(Verdict.PENDING, reason="needs signoff", approval_id="ap1", skill="r")}
    )
    st, h, _ = make(tmp_path, [manifest("r")], eng)
    d, reason = decided(await h.pre_tool_use(pre("Skill", skill="r")))
    assert d == "deny" and "ap1" in reason
    evs = events(st)
    assert [e.type for e in evs] == ["gate", "approval_requested"]
    assert evs[1].data["approval_id"] == "ap1"


async def test_unknown_skill_denied(tmp_path):
    _, h, _ = make(tmp_path, [manifest("a")])
    d, _ = decided(await h.pre_tool_use(pre("Skill", skill="ghost")))
    assert d == "deny"


async def test_engine_error_fails_closed(tmp_path):
    class Boom(FakeEngine):
        async def evaluate(self, *a):
            raise RuntimeError("x")

    _, h, _ = make(tmp_path, [manifest("a")], Boom())
    d, _ = decided(await h.pre_tool_use(pre("Skill", skill="a")))
    assert d == "deny"


async def test_ledger_gates_tool_calls_and_names_unlocker(tmp_path):
    rn = manifest("release-notes", ["Bash(python3 scripts/:*)"])
    st, h, _ = make(tmp_path, [rn])
    d, reason = decided(await h.pre_tool_use(pre("Bash", command="python3 scripts/x.py")))
    assert d == "deny" and "release-notes" in reason
    await h.pre_tool_use(pre("Skill", skill="release-notes"))
    d, _ = decided(await h.pre_tool_use(pre("Bash", command="python3 scripts/x.py")))
    assert d == "allow"
    d, _ = decided(await h.pre_tool_use(pre("Bash", command="rm -rf / && python3 scripts/x.py")))
    assert d == "deny"


async def test_bypass_protection_blocks_unloaded_skill_files(tmp_path):
    st, h, _ = make(tmp_path, [manifest("secret")])
    path = str(st.skills_dir / "secret" / "SKILL.md")
    d, reason = decided(await h.pre_tool_use(pre("Read", file_path=path)))
    assert d == "deny" and "not been loaded" in reason
    d, _ = decided(await h.pre_tool_use(pre("Read", file_path=".claude/skills/secret/SKILL.md")))
    assert d == "deny"
    d, _ = decided(await h.pre_tool_use(pre("Grep", pattern="x", path=str(st.skills_dir))))
    assert d == "deny"
    d, _ = decided(await h.pre_tool_use(pre("Bash", command="cat .claude/skills/*/SKILL.md")))
    assert d == "deny"
    await h.pre_tool_use(pre("Skill", skill="secret"))
    d, _ = decided(await h.pre_tool_use(pre("Read", file_path=path)))
    assert d == "allow"


async def test_symlinked_skill_dir_is_protected(tmp_path):
    st, h, _ = make(tmp_path, [manifest("a")])
    real = tmp_path / "real"
    real.mkdir()
    (real / "SKILL.md").write_text("x")
    (st.skills_dir / "linked").symlink_to(real)
    d, _ = decided(
        await h.pre_tool_use(pre("Read", file_path=str(st.skills_dir / "linked/SKILL.md")))
    )
    assert d == "deny"


async def test_files_confined_to_workspace(tmp_path):
    st, h, _ = make(tmp_path, [])
    d, reason = decided(await h.pre_tool_use(pre("Read", file_path="/etc/passwd")))
    assert d == "deny" and "outside" in reason
    st.workspace.mkdir(parents=True, exist_ok=True)
    (st.workspace / "notes.txt").write_text("hi")
    d, _ = decided(await h.pre_tool_use(pre("Read", file_path="notes.txt")))
    assert d == "allow"
    d, _ = decided(await h.pre_tool_use(pre("Read", file_path="../ws2/x")))
    assert d == "deny"


async def test_user_prompt_submit_injects_notes(tmp_path):
    _, h, _ = make(tmp_path, [], notes=("Skill 'w' is unavailable: no network",))
    out = await h.user_prompt_submit({})
    assert "unavailable" in out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"


async def test_user_prompt_submit_blocks_on_precondition(tmp_path):
    eng = FakeEngine(pre=decision(Verdict.DENY, reason="maintenance window", skill=None))
    st, h, _ = make(tmp_path, [], eng, precondition_gates=["g"])
    out = await h.user_prompt_submit({})
    assert out["decision"] == "block" and "maintenance" in out["reason"]
    assert st.halt_reasons == ["maintenance window"]
    assert [e.type for e in events(st)] == ["gate", "halted"]


def test_tool_names():
    assert tool_names(["Bash(git:*)", "Read", "Bash(ls)", "mcp__x__*"]) == ["Bash", "Read"]


def test_build_options(tmp_path):
    from hollow.adapters.claude_sdk import ClaudeSDKAdapter

    rn = manifest("release-notes", ["Bash(python3 scripts/:*)", "Read"])
    st, h, eng = make(tmp_path, [rn])
    ad = ClaudeSDKAdapter(eng, model="m", cli_path="/x/claude")  # type: ignore[arg-type]
    opts = ad.build_options(st, st.plan, h)
    assert opts.tools == ["Skill", "Read", "Glob", "Grep", "Bash"]
    assert opts.skills == ["release-notes"] and opts.setting_sources == ["project"]
    assert opts.strict_mcp_config and opts.cwd == st.workspace
    assert "hollow agent" in opts.system_prompt
    assert set(opts.hooks) == {"PreToolUse", "UserPromptSubmit"}


@pytest.mark.parametrize("n", [1])
def test_concurrent_sessions_have_separate_state(tmp_path, n):
    a, _, _ = make(tmp_path / "a", [manifest("x")])
    b, _, _ = make(tmp_path / "b", [manifest("x")])
    a.loaded.add("x")
    assert "x" not in b.loaded and a.queue is not b.queue


async def test_bash_absolute_workspace_paths_match_relative_patterns(tmp_path):
    rn = manifest("rn", ["Bash(printf:*)", "Bash(python3 .claude/skills/rn/scripts/:*)"])
    st, h, _ = make(tmp_path, [rn])
    await h.pre_tool_use(pre("Skill", skill="rn"))
    ws = st.workspace
    ok = f"printf 'a\\n' | python3 {ws}/.claude/skills/rn/scripts/fmt.py 1.2"
    assert decided(await h.pre_tool_use(pre("Bash", command=ok)))[0] == "allow"
    escape = f"python3 {ws}/.claude/skills/rn/scripts/../../../../evil.py"
    assert decided(await h.pre_tool_use(pre("Bash", command=escape)))[0] == "deny"
    other = "python3 /tmp/elsewhere/.claude/skills/rn/scripts/fmt.py"
    assert decided(await h.pre_tool_use(pre("Bash", command=other)))[0] == "deny"
