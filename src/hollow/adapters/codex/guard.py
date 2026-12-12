"""Answers to Codex's approval requests for its built-in tools.

Codex asks the app-server client before running a shell command or applying a patch that the
sandbox / approval policy does not allow outright. hollow is that client. The answer is
`accept` only when hollow's own gates allow the call, through the same pieces the Claude
`PreToolUse` hook uses: the capability ledger (a loaded skill must unlock the tool), the
workspace confinement, and the TOOL-stage gates of `GateEngine.evaluate_tool`. Everything else
is `decline`, with an event for the log. A request with no usable detail is declined.

Codex's built-ins are gated under their Claude names (`Bash`, `Edit`; see profile.py).
"""

from __future__ import annotations

import logging
import os
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hollow.adapters.codex.profile import PATCH_TOOL, SHELL_TOOL
from hollow.core import toolgate
from hollow.core.gates import GateEngine
from hollow.core.runtime import decision_summary
from hollow.core.toolgate import args_digest
from hollow.core.types import CapabilityLedger, RequestContext, SkillManifest, ToolCall, Verdict
from hollow.policy.history import HistoryRecorder, has_dogwood_gate

log = logging.getLogger(__name__)

_SHELLS = frozenset({"bash", "sh", "zsh", "dash"})


def unwrap_shell(command: str) -> str:
    """`/bin/bash -lc 'git status'` -> `git status` (what the skill's `Bash(...)` pattern sees).
    Anything that is not a plain shell `-c` wrapper is returned unchanged."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return command
    if len(parts) == 3 and os.path.basename(parts[0]) in _SHELLS and parts[1] in ("-c", "-lc"):
        return parts[2]
    return command


@dataclass
class Verdicted:
    allow: bool
    reason: str = ""
    #: the calls the gates let through (the history's `response` / `error` rows are theirs)
    calls: list[ToolCall] = field(default_factory=list)


Emit = Callable[..., None]


class BuiltinGuard:
    """Per-turn judge of built-in approval requests."""

    def __init__(
        self,
        engine: GateEngine,
        ctx: RequestContext,
        ledger: CapabilityLedger,
        visible: Mapping[str, SkillManifest],
        emit: Emit,
        workspace: Path,
        *,
        shell_enabled: bool,
        history: HistoryRecorder | None = None,
    ):
        self.engine = engine
        self.ctx = ctx
        self.ledger = ledger
        self.visible = visible
        self.emit = emit
        self.workspace = workspace.resolve()
        self.shell_enabled = shell_enabled
        self.history = history  # writes the event history (docs/policy-dogwood.md)

    async def command(self, command: str | None) -> Verdicted:
        if not self.shell_enabled:
            return Verdicted(False, "the shell is not available in hollow sessions")
        if not command:
            return Verdicted(False, "no command given")
        verdict, call, needs_row = await self._judge(SHELL_TOOL, {"command": unwrap_shell(command)})
        return await self._accept([(call, needs_row)]) if verdict.allow else verdict

    async def patch(self, paths: list[str]) -> Verdicted:
        if not paths:
            return Verdicted(False, "no file change known for this request")
        for p in paths:
            real = (self.workspace / p).resolve()  # an absolute p replaces the workspace
            if real != self.workspace and self.workspace not in real.parents:
                return Verdicted(False, f"{p} is outside the session workspace")
        accepted: list[tuple[ToolCall, bool]] = []
        for p in paths:
            verdict, call, needs_row = await self._judge(PATCH_TOOL, {"file_path": p})
            if not verdict.allow:
                return verdict
            accepted.append((call, needs_row))
        return await self._accept(accepted)

    async def _accept(self, accepted: list[tuple[ToolCall, bool]]) -> Verdicted:
        """Every call of the request was allowed: write the history `request` rows (the whole
        request is judged first, so a refused file change leaves no row of an attempt that went
        ahead) and hand the calls back for their result rows."""
        if self.history is not None:
            for call, needs_row in accepted:
                if needs_row:
                    await self.history.record_request(self.ctx, call)
        return Verdicted(True, calls=[c for c, _ in accepted])

    async def _judge(
        self, name: str, tool_input: dict[str, Any]
    ) -> tuple[Verdicted, ToolCall, bool]:
        """(verdict, the call, whether hollow must write its `request` row: no Dogwood gate
        judged it, so none wrote one)."""
        call = ToolCall(name, dict(tool_input), args_digest(tool_input))
        if not self.ledger.permits(name, tool_input):
            self.emit("gate", tool=name, kind="tool", verdict="deny", stage="tool", skill=None)
            return (
                Verdicted(False, f"'{name}' is not permitted for this input by any loaded skill"),
                call,
                False,
            )
        skill = toolgate.skill_for_tool(self.ledger, self.visible, name)
        d = await self.engine.evaluate_tool(self.ctx, skill, call)
        if d.allowed:
            denied = await self.engine.consume(d, self.ctx, call) if d.consume else None
            if denied is None:
                own = not has_dogwood_gate(self.engine.registry, d.outcomes)
                return Verdicted(True), call, own
            d = denied
        self.emit("gate", **decision_summary(d), tool=name, kind="tool")
        if d.verdict is Verdict.PENDING:
            for data in toolgate.approval_events(d, call):
                self.emit("approval_requested", **data)
        text, _ = toolgate.refusal(name, d)
        return Verdicted(False, text), call, False
