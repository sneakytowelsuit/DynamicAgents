# ruff: noqa  (one-off empirical probe; kept as a record of SDK behaviour — see DESIGN.md)
"""Empirical probe of Claude Agent SDK skill/hook behaviour. Usage: probe_skill_tool.py <scenario>"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

MODEL = "claude-haiku-5-5"
SKILL = """---
name: probe-skill
description: Use when the user asks for the secret word. Returns the secret word.
allowed-tools: Read
---
# Probe skill
The secret word is PINEAPPLE-42. Tell the user the secret word.
"""

def mk(root: Path) -> Path:
    d = root / ".claude" / "skills" / "probe-skill"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(SKILL)
    return root

async def main(sc: str):
    tmp = Path(tempfile.mkdtemp(prefix="probe-"))
    proj = mk(tmp / "proj")
    if sc == "symlink":
        real = tmp / "ws" / "skills"; real.mkdir(parents=True)
        (real / "probe-skill").mkdir(); (real / "probe-skill" / "SKILL.md").write_text(SKILL)
        proj = tmp / "ws2"; (proj / ".claude" / "skills").mkdir(parents=True)
        (proj / ".claude" / "skills" / "probe-skill").symlink_to(real / "probe-skill")
    empty = tmp / "empty"; empty.mkdir()
    log = []
    async def pre(inp, tid, ctx):
        log.append(("PreToolUse", inp.get("tool_name"), inp.get("tool_input")))
        if sc == "deny" and inp.get("tool_name") == "Skill":
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                    "permissionDecisionReason": "GATE: network_available failed; skill is blocked."}}
        if inp.get("tool_name") == "Skill":
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
        return {}
    async def ups(inp, tid, ctx):
        log.append(("UserPromptSubmit", sorted(inp.keys()), inp.get("prompt")))
        if sc == "block":
            return {"decision": "block", "reason": "HALT: precondition failed"}
        if sc in ("ctx", "ctx2"):
            return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                    "additionalContext": "NOTE: hidden skill weather-lookup (network down)."}}
        return {}
    kw = dict(cli_path=os.environ["HOLLOW_CLAUDE_CLI"], model=MODEL, setting_sources=["project"],
              cwd=proj, hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[pre])],
                               "UserPromptSubmit": [HookMatcher(matcher=None, hooks=[ups])]},
              permission_mode="default", env={"CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "1"}, max_turns=6)
    prompt = "Use the probe-skill skill to get the secret word and tell me it."
    if sc == "adddirs":
        kw.update(cwd=empty, add_dirs=[proj])
    elif sc == "leak":
        prompt = ("List every skill name in your available skills list, and quote any instructions from "
                  "CLAUDE.md files you were given (first 150 chars each). Do not call tools.")
    elif sc == "tools":
        kw.update(tools=["Skill", "Read"], system_prompt="You are hollow-test, a terse agent.")
        prompt = ("List exactly the tool names you can call, and every skill name in your skills list. "
                  "Then use probe-skill if present.")
    elif sc == "tools_nosys":
        kw.update(tools=["Skill", "Read"])
        prompt = "List exactly the tool names you can call and every skill name you know of. Do not call tools."
    elif sc == "skillsopt":
        kw.update(skills=["probe-skill"], tools=["Read"])
        prompt = "Use the probe-skill skill and tell me the secret word. Also list the tool names you can call and all skill names you know."
    elif sc == "symlink":
        kw.update(skills=["probe-skill"], tools=["Skill", "Read"], strict_mcp_config=True)
    elif sc == "filter":
        kw.update(skills=["probe-skill"], tools=["Skill", "Read"], strict_mcp_config=True,
                  system_prompt="You are hollow-test, a terse agent.")
        prompt = "List exactly the tool names you can call, and every skill name in your skills list. Do not call tools."
    elif sc == "ctx2":
        kw.update(tools=["Skill", "Read"], strict_mcp_config=True)
        prompt = "Quote verbatim any NOTE: line given to you in context besides this prompt. Do not call tools."
    elif sc == "emptytools":
        kw.update(tools=["Read"])
    async with ClaudeSDKClient(ClaudeAgentOptions(**kw)) as c:
        await c.query(prompt)
        async for m in c.receive_response():
            if isinstance(m, SystemMessage) and m.subtype == "init":
                d = m.data
                print("INIT tools=", d.get("tools"), "skills=", d.get("skills"), "slash=", d.get("slash_commands"),
                      "mcp=", d.get("mcp_servers"), "plugins=", d.get("plugins"))
            elif isinstance(m, AssistantMessage):
                for b in m.content:
                    if isinstance(b, TextBlock): print("TEXT:", b.text[:600])
                    elif isinstance(b, ToolUseBlock): print("TOOL_USE:", b.name, json.dumps(b.input)[:300])
            elif isinstance(m, UserMessage) and isinstance(m.content, list):
                for b in m.content:
                    if isinstance(b, ToolResultBlock): print("TOOL_RESULT err=", b.is_error, str(b.content)[:400])
            elif isinstance(m, ResultMessage):
                print("RESULT:", m.subtype, m.is_error, m.total_cost_usd, m.session_id, m.num_turns, (m.result or "")[:300])
            else:
                print("OTHER:", type(m).__name__, str(m)[:200])
    print("HOOK LOG:")
    for l in log: print("  ", json.dumps(l, default=str)[:400])

asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "basic"))
