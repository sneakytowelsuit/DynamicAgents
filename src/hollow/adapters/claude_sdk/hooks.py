"""Hook logic: gate enforcement for the Claude SDK. Pure async functions over SessionState, so
they are unit-testable without the SDK or the network.

Hook outputs follow the shapes verified against the CLI (see scripts/probe_skill_tool.py):
  PreToolUse allow/deny -> {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                            "permissionDecision": "allow"|"deny", "permissionDecisionReason": ...}}
  UserPromptSubmit block -> {"decision": "block", "reason": ...}
  UserPromptSubmit context -> {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                            "additionalContext": ...}}
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from hollow.adapters.claude_sdk.profile import CLAUDE_PROFILE
from hollow.adapters.claude_sdk.session import SessionState
from hollow.core import problems as P
from hollow.core import toolgate
from hollow.core.gates import GateEngine
from hollow.core.loading import NO_BYPASS, load_skill
from hollow.core.runtime import decision_summary, halted_data
from hollow.core.toolgate import args_digest
from hollow.core.types import (
    CapabilityLedger,
    ToolCall,
    Verdict,
)
from hollow.policy.history import HistoryRecorder, has_dogwood_gate

log = logging.getLogger(__name__)

SKILL_TOOL = CLAUDE_PROFILE.skill_tool or "Skill"
FILE_TOOLS = frozenset({"Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob", "Grep", "LS"})
_PATH_KEYS = ("file_path", "path", "notebook_path")
_NO_BYPASS = NO_BYPASS


def _is_allow(result: Mapping[str, Any]) -> bool:
    return result.get("hookSpecificOutput", {}).get("permissionDecision") == "allow"


def pre_decision(
    allow: bool, reason: str | None = None, problem: Any | None = None
) -> dict[str, Any]:
    if problem is not None and reason:
        reason = P.with_problem(reason, problem)
    out: dict[str, Any] = {
        "hookEventName": "PreToolUse",
        "permissionDecision": "allow" if allow else "deny",
    }
    if reason:
        out["permissionDecisionReason"] = reason
    return {"hookSpecificOutput": out}


def defer_decision(reason: str) -> dict[str, Any]:
    """PreToolUse `defer`: end the turn with `tool_deferred` so the call is resumed (its hook runs
    again) once the approval is decided. Precedence in the CLI: deny > defer > ask > allow."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "defer",
            "permissionDecisionReason": reason,
        }
    }


class HookLogic:
    def __init__(
        self,
        state: SessionState,
        engine: GateEngine,
        *,
        precondition_gates: Sequence[str] = (),
        ledger_factory: Callable[[Sequence[str]], CapabilityLedger] | None = None,
        confine_files: bool = True,
        extra_roots: Sequence[Path] = (),
        skills_subdir: str = ".claude/skills",
        defer_pending: bool = False,
        history: HistoryRecorder | None = None,
    ):
        self.defer_pending = defer_pending
        self.history = history  # writes the event history (docs/policy-dogwood.md)
        self.state = state
        self.engine = engine
        self.precondition_gates = tuple(precondition_gates)
        self.ledger_factory = ledger_factory
        self.confine_files = confine_files
        self.extra_roots = tuple(extra_roots)
        self.skills_subdir = skills_subdir.strip("/")

    # -- PreToolUse ------------------------------------------------------------------

    async def pre_tool_use(self, input_data: Mapping[str, Any], *_: Any) -> dict[str, Any]:
        name = input_data.get("tool_name", "")
        tool_input = input_data.get("tool_input") or {}
        try:
            if name == SKILL_TOOL:
                return await self._on_skill(tool_input)
            result = self._on_tool(name, tool_input)
            if not _is_allow(result) and await self._sync_ledger():
                result = self._on_tool(name, tool_input)  # a skill was loaded through the gateway
            if _is_allow(result) and not CLAUDE_PROFILE.naming.is_mcp(name):
                # Harness built-ins: TOOL-stage gates. MCP tools are gated at the gateway
                # (their call does not reach it twice), so they are not judged here.
                return await self._tool_gates(name, tool_input)
            return result
        except Exception:  # fail closed
            log.exception("hook error for tool %s", name)
            return pre_decision(
                False,
                "hollow hook error; blocked (fail closed).",
                self._tool_problem(P.PROBLEM_INTERNAL, "hook error; blocked (fail closed)"),
            )

    async def _sync_ledger(self) -> bool:
        """Adopt skills the gateway's `load_skill` unlocked (they are in the durable ledger, not
        in this warm session's memory). True when something new was unlocked. A skill that is not
        visible here, or whose digest changed since it was loaded, is not adopted."""
        st = self.state
        if st.ledgers is None:
            return False
        try:
            entries = await st.ledgers.load(st.session_id)
        except Exception:
            log.exception("could not read the session ledger")
            return False
        new = False
        for e in entries:
            m = st.visible.get(e.skill)
            if e.skill in st.loaded or m is None:
                continue
            if e.digest and m.digest and e.digest != m.digest:
                continue
            st.ledger.unlock(m)
            st.loaded.add(e.skill)
            st.emit(
                "skill_loaded", skill=e.skill, unlocked_tools=list(m.allowed_tools), via="gateway"
            )
            new = True
        return new

    async def _tool_gates(self, name: str, tool_input: Mapping[str, Any]) -> dict[str, Any]:
        """TOOL-stage gates for a harness built-in (operator `tool_gates` union the loaded
        skill's `hollow-tool-requires`). Same engine method and problem payloads as the
        gateway. A `call`-scope grant is consumed here, at the last point before the harness
        runs the tool."""
        st = self.state
        assert st.plan is not None
        ctx = st.plan.request
        call = ToolCall(name, dict(tool_input), args_digest(tool_input))
        skill = toolgate.skill_for_tool(st.ledger, st.visible, name)
        d = await self.engine.evaluate_tool(ctx, skill, call)
        if d.allowed:
            denied = await self.engine.consume(d, ctx, call) if d.consume else None
            if denied is None:
                if self.history is not None and not has_dogwood_gate(
                    self.engine.registry, d.outcomes
                ):  # a Dogwood gate wrote its own request row; otherwise this is the record
                    await self.history.record_request(ctx, call)
                return pre_decision(True)
            d = denied
        st.emit("gate", **decision_summary(d), tool=name, kind="tool")
        if d.verdict is Verdict.PENDING:
            for data in toolgate.approval_events(d, call):
                st.emit("approval_requested", **data)
        elif d.halt:
            reasons = d.reasons or ["a gate halted the request"]
            st.halt_reasons = reasons
            st.emit("halted", **halted_data(reasons, [d]))
            if st.interrupt is not None:
                asyncio.create_task(st.interrupt())
        text, prob = toolgate.refusal(name, d)
        if d.verdict is Verdict.PENDING and self.defer_pending:
            # Hold the call instead of denying it: the turn ends as `tool_deferred` and the call
            # (hook included) runs again when the approval's resume turn starts.
            st.deferred = name
            st.deferred_text = text
            return defer_decision(text)
        return pre_decision(False, text)

    # -- PostToolUse (event history) ---------------------------------------------------

    async def post_tool_use(self, input_data: Mapping[str, Any], *_: Any) -> dict[str, Any]:
        await self._record_result(input_data, ok=True)
        return {}

    async def post_tool_failure(self, input_data: Mapping[str, Any], *_: Any) -> dict[str, Any]:
        await self._record_result(input_data, ok=False)
        return {}

    async def _record_result(self, input_data: Mapping[str, Any], *, ok: bool) -> None:
        """The built-in tool ran: a `response` (or, on failure, an `error`) event. MCP tools go
        through the gateway, which records them; the Skill tool is recorded when it is loaded."""
        name = input_data.get("tool_name", "")
        st = self.state
        if self.history is None or st.plan is None:
            return
        if name == SKILL_TOOL or CLAUDE_PROFILE.naming.is_mcp(name):
            return
        tool_input = input_data.get("tool_input") or {}
        try:
            call = ToolCall(name, dict(tool_input), args_digest(tool_input))
            await self.history.record_result(st.plan.request, call, ok=ok)
        except Exception:
            log.exception("could not record the result of %s", name)

    def _tool_problem(self, slug: str, detail: str, **ext: Any) -> Any:
        req = self.state.plan.request if self.state.plan else None
        return P.tool_problem(
            slug,
            detail,
            base_uri=self.engine.base_uri,
            session_id=req.session_id if req else None,
            request_id=req.request_id if req else None,
            **ext,
        )

    async def _on_skill(self, tool_input: Mapping[str, Any]) -> dict[str, Any]:
        st = self.state
        assert st.plan is not None
        skill_name = str(tool_input.get("skill") or tool_input.get("name") or "")
        skill = st.visible.get(skill_name)
        if skill is None:
            msg = f"Skill '{skill_name}' is not available in this session."
            return pre_decision(
                False,
                msg,
                self._tool_problem(P.PROBLEM_SKILL_UNAVAILABLE, msg, skill=skill_name),
            )
        res = await load_skill(
            self.engine,
            st.plan.request,
            skill,
            st.ledger,
            st.ledgers,
            loaded=skill_name in st.loaded,
        )
        for type_, data in res.events:
            st.emit(type_, **data)
        if res.allowed:
            st.loaded.add(skill_name)
            if self.history is not None:
                await self.history.record_skill_load(st.plan.request, skill_name)
            return pre_decision(True)
        if res.halt:
            st.halt_reasons = res.halt_reasons
            if st.interrupt is not None:
                asyncio.create_task(st.interrupt())
        return pre_decision(False, res.text, res.problem)

    def _on_tool(self, name: str, tool_input: Mapping[str, Any]) -> dict[str, Any]:
        st = self.state
        blocked = self._skill_dir_violation(name, tool_input)
        if blocked:
            return pre_decision(
                False,
                f"Blocked: '{blocked}' is a skill that has not been loaded (or was denied). "
                f"Skill files are only readable after the skill loads through the Skill tool."
                + _NO_BYPASS,
                self._tool_problem(
                    P.PROBLEM_SKILL_NOT_LOADED,
                    f"'{blocked}' has not been loaded",
                    skill=blocked,
                    tool=name,
                ),
            )
        if self.confine_files and name in FILE_TOOLS:
            outside = self._outside_root(tool_input)
            if outside:
                msg = f"Blocked: {outside} is outside this session's workspace."
                return pre_decision(
                    False,
                    msg,
                    self._tool_problem(P.PROBLEM_TOOL_NOT_PERMITTED, msg, tool=name),
                )
        if st.ledger.permits(name, self._workspace_relative(name, tool_input)):
            return pre_decision(True)
        unlockers = self._unlockers(name, tool_input)
        if unlockers:
            hint = (
                f" It would be unlocked by loading skill {', '.join(repr(u) for u in unlockers)}."
            )
        else:
            hint = " No available skill unlocks it."
        allowed = sorted(
            p for ps in st.ledger.unlocked_by().values() for p in ps if p.startswith(f"{name}(")
        )
        if allowed:
            # Let the model self-correct (e.g. drop an interpreter flag it improvised).
            hint += (
                f" Loaded skills permit only these {name} forms (paths relative to the "
                f"working directory; every piped/chained part must match): {', '.join(allowed)}."
            )
        return pre_decision(
            False,
            f"Tool '{name}' is not permitted for this input.{hint}",
            self._tool_problem(
                P.PROBLEM_TOOL_NOT_PERMITTED,
                f"Tool '{name}' is not permitted for this input.",
                tool=name,
                **({"unlocked_by": unlockers} if unlockers else {}),
            ),
        )

    def _workspace_relative(self, name: str, tool_input: Mapping[str, Any]) -> Mapping[str, Any]:
        """Skill `allowed-tools` patterns are written relative to the session workspace
        (e.g. `Bash(python3 .claude/skills/x/scripts/:*)`), but models often use absolute
        paths. Rewrite `<workspace>/` to `` in Bash commands before the ledger check. Any
        resulting `..` escape is still rejected by the ledger."""
        cmd = tool_input.get("command")
        if name != "Bash" or not isinstance(cmd, str):
            return tool_input
        ws = self.state.workspace
        for prefix in {f"{ws}/", f"{os.path.realpath(ws)}/"}:
            cmd = cmd.replace(prefix, "")
        return {**tool_input, "command": cmd}

    # -- bypass protection --------------------------------------------------------------

    def _real(self, p: str) -> str:
        base = self.state.workspace
        return os.path.realpath(p if os.path.isabs(p) else base / p)

    def _skill_dir_violation(self, tool: str, tool_input: Mapping[str, Any]) -> str | None:
        """Name of the not-yet-loaded skill the call touches (or '<skills dir>')."""
        st = self.state
        root_raw = os.path.normpath(st.skills_dir)
        root_real = os.path.realpath(st.skills_dir)
        if tool == "Bash":
            return self._bash_violation(str(tool_input.get("command", "")))
        for p in self._paths(tool_input):
            for root in {root_raw, root_real}:
                joined = p if os.path.isabs(p) else st.workspace / p
                cand = {os.path.normpath(joined), self._real(p)}
                for c in cand:
                    if c == root or c.startswith(root + os.sep):
                        seg = c[len(root) :].lstrip(os.sep).split(os.sep)[0]
                        if seg and seg in st.loaded:
                            continue
                        return seg or "<skills directory>"
        return None

    def _bash_violation(self, command: str) -> str | None:
        st = self.state
        roots = {self.skills_subdir, str(st.skills_dir), os.path.realpath(st.skills_dir)}
        for r in roots:
            for m in re.finditer(re.escape(r) + r"/?([^/\s'\"]*)", command):
                if m.group(1) not in st.loaded:
                    return m.group(1) or "<skills directory>"
        return None

    @staticmethod
    def _paths(tool_input: Mapping[str, Any]) -> list[str]:
        out = [tool_input[k] for k in _PATH_KEYS if isinstance(tool_input.get(k), str)]
        pat = tool_input.get("pattern")
        if isinstance(pat, str) and os.path.isabs(pat):
            out.append(pat.split("*")[0] or "/")
        return out

    def _outside_root(self, tool_input: Mapping[str, Any]) -> str | None:
        roots = [os.path.realpath(self.state.workspace), *map(os.path.realpath, self.extra_roots)]
        for p in self._paths(tool_input):
            rp = self._real(p)
            if not any(rp == r or rp.startswith(r + os.sep) for r in roots):
                return p
        return None

    def _unlockers(self, tool: str, tool_input: Mapping[str, Any]) -> list[str]:
        st = self.state
        if self.ledger_factory is None:
            return []
        out = []
        for name, skill in st.visible.items():
            if name in st.loaded or not skill.allowed_tools:
                continue
            probe = self.ledger_factory(())
            probe.unlock(skill)
            if probe.permits(tool, tool_input):
                out.append(name)
        return out

    # -- UserPromptSubmit ------------------------------------------------------------

    async def user_prompt_submit(self, input_data: Mapping[str, Any], *_: Any) -> dict[str, Any]:
        st = self.state
        assert st.plan is not None
        if self.precondition_gates:
            decision = await self.engine.preconditions(st.plan.request, self.precondition_gates)
            if not decision.allowed:
                st.emit("gate", **decision_summary(decision))
                reasons = decision.reasons or ["precondition failed"]
                st.halt_reasons = reasons
                st.emit("halted", **halted_data(reasons, [decision]))
                prob = decision.problem()
                text = P.model_headline(prob) if prob else P.model_reasons(reasons, "denied")
                return {"decision": "block", "reason": P.with_problem(text, prob) if prob else text}
        notes = st.plan.context_notes
        if notes:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": "\n".join(notes),
                }
            }
        return {}
