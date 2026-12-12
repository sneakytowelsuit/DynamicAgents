"""`hollow` REPL: a multi-turn session over HollowRuntime + the Claude SDK adapter."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

from hollow.adapters.claude_sdk import ClaudeSDKAdapter
from hollow.core import rbac
from hollow.core.config import HollowConfig, load_config
from hollow.core.types import (
    ApprovalState,
    HollowEvent,
    InvokeKind,
    InvokeRequest,
    Policy,
    Principal,
    RequestContext,
    server_trusted,
)
from hollow.host import AgentHost, HostError
from hollow.host.factory import build_host
from hollow.host.stores import Stores, open_stores

HELP = """[bold]Commands[/bold]
  /skills                 visible and hidden skills (and why)
  /approvals              approvals in this session
  /approve <id> [note]    grant an approval
  /reject <id> [note]     reject an approval
  /whoami                 principal and policy
  /su <name> [roles]      act as another principal (roles comma-separated), e.g. /su dave director
  /policy allow|deny <glob>   adjust skill policy for this session
  /new                    start a new session
  /quit                   exit"""


@dataclass
class ReplState:
    config: HollowConfig
    host: AgentHost
    stores: Stores
    principal: Principal
    console: Console
    requester: Principal | None = None  # who last prompted: continuations run as them
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    allow: list[str] = field(default_factory=lambda: ["*"])
    deny: list[str] = field(default_factory=list)
    last_plan: dict[str, Any] | None = None
    pending_retry: list[str] = field(default_factory=list)

    def policy(self) -> Policy:
        return Policy(allow_skills=tuple(self.allow), deny_skills=tuple(self.deny))

    @property
    def adapter(self) -> ClaudeSDKAdapter:
        return self.host.adapter  # type: ignore[return-value]

    @property
    def approvals(self):  # noqa: ANN201
        return self.stores.approvals

    def context(self, prompt: str, *, as_requester: bool = False) -> RequestContext:
        who = (self.requester or self.principal) if as_requester else self.principal
        return RequestContext(
            self.session_id,
            uuid.uuid4().hex[:8],
            who,
            prompt,
            self.policy(),
            approvals=self.approvals,
            rbac=self.config.rbac.hierarchy(),
            trusted=server_trusted(who, self.config.trusted_attributes),
        )


async def build_state(
    config_path: str,
    *,
    user: str,
    roles: Sequence[str],
    model: str | None,
    no_router: bool,
    console: Console,
    session_id: str | None = None,
) -> ReplState:
    """Stores come from HOLLOW_DATABASE_URL when set (sessions then survive REPL restarts and
    can be resumed with --session <id>); otherwise they live in memory for this process."""
    config = load_config(config_path)
    stores = await open_stores(os.environ.get("HOLLOW_DATABASE_URL"))
    overrides: dict[str, Any] = {"model": model} if model else {}
    host = build_host(config_path, stores, config=config, with_router=not no_router, **overrides)
    st = ReplState(
        config,
        host,
        stores,
        Principal(user, name=user, roles=frozenset(roles)),
        console,
    )
    if session_id:
        st.session_id = session_id
        rec = await stores.sessions.get(session_id)
        if rec is not None:
            st.requester = rec.owner
    return st


# -- rendering ---------------------------------------------------------------------------


def render_event(st: ReplState, e: HollowEvent) -> None:
    c, d = st.console, e.data
    if e.type == "text":
        c.print(escape(d["text"]))
    elif e.type == "tool_use":
        c.print(f"[dim]tool {d['name']}: {escape(str(d['input'])[:160])}[/dim]")
    elif e.type == "tool_result":
        style = "red" if d.get("is_error") else "dim"
        c.print(f"[{style}]  -> {escape(str(d['content'])[:160])}[/{style}]")
    elif e.type == "plan":
        st.last_plan = dict(d)
        if d.get("hidden") or d.get("notes"):
            hidden = ", ".join(f"{k}" for k in d["hidden"])
            c.print(f"[dim]plan: visible={d['visible']} hidden=[{escape(hidden)}][/dim]")
    elif e.type == "gate":
        verdict = d["verdict"]
        color = {"allow": "green", "deny": "red", "pending": "yellow"}[verdict]
        who = d["skill"] or "(preconditions)"
        line = f"[bold {color}]gate {d['stage']} {who}: {verdict}{' HALT' if d['halt'] else ''}[/]"
        for r in d["reasons"]:
            line += f"\n  [{color}]- {escape(r)}[/{color}]"
        c.print(Panel(line, border_style=color, padding=(0, 1)))
    elif e.type == "skill_loaded":
        c.print(
            f"[green]skill loaded: {d['skill']}[/green] unlocks={d.get('unlocked_tools') or '-'}"
        )
    elif e.type == "approval_requested":
        st.pending_retry.append(d["skill"] or "")
        c.print(
            f"[yellow]approval requested {d['approval_id']} ({d['skill']}): "
            f"{escape(str(d['reason']))}[/yellow]"
        )
    elif e.type == "halted":
        c.print(f"[bold red]HALTED: {escape('; '.join(d['reasons']))}[/bold red]")
    elif e.type == "error":
        c.print(f"[bold red]error: {escape(str(d['message']))}[/bold red]")
    elif e.type == "done":
        if d.get("cost_usd") is not None:
            c.print(f"[dim]done: ${d['cost_usd']:.4f}, {d.get('num_turns')} turns[/dim]")


async def run_turn(st: ReplState, prompt: str, *, continuation: bool = False) -> None:
    """A typed prompt runs as the acting principal (who becomes the session's requester); a
    continuation after an approval runs as that requester, never as the approver."""
    if not continuation and st.requester is None:
        st.requester = st.principal  # first prompt makes the session theirs (the host enforces it)
    st.pending_retry = []
    who = (st.requester or st.principal) if continuation else st.principal
    req = InvokeRequest(
        InvokeKind.RESUME if continuation else InvokeKind.MESSAGE,
        st.session_id,
        uuid.uuid4().hex[:8],
        who,
        prompt=prompt,
        policy=st.policy(),
        user_token="repl",  # a local user is always present (no real token)
    )
    try:
        async for e in st.host.invoke_stream(req):
            render_event(st, e)
    except HostError as e:
        st.console.print(f"[red]{escape(str(e))}[/red]")
        return
    await offer_approvals(st)


async def offer_approvals(st: ReplState) -> None:
    """ASK-mode gates: let the user approve inline, then have the agent retry."""
    pending = [
        a
        for a in await st.approvals.list_for_session(st.session_id)
        if a.state is ApprovalState.REQUESTED
    ]
    granted: list[str] = []
    for a in pending:
        ans = await asyncio.to_thread(
            input,
            f"[{_who(st.principal)}] Approve '{a.gate}' for skill '{a.skill}' ({a.reason})? [y/N] ",
        )
        want = ans.strip().lower() in ("y", "yes")
        try:
            await rbac.decide(
                st.approvals,
                a.id,
                st.principal,
                granted=want,
                hierarchy=st.config.rbac.hierarchy(),
            )
        except rbac.ApprovalForbidden as e:
            st.console.print(
                f"[red]not allowed: {escape(str(e))}[/red] [dim](still pending; "
                "/su to an eligible approver, then /approve)[/dim]"
            )
            continue
        if want:
            granted.append(a.skill or "")
            st.console.print(f"[green]approved {a.id}[/green]")
        else:
            st.console.print(f"[red]rejected {a.id}[/red]")
    if granted:
        names = ", ".join(sorted(set(granted)))
        await run_turn(
            st,
            f"Approval was granted for: {names}. Please retry the request I made before.",
            continuation=True,
        )


# -- commands ----------------------------------------------------------------------------


async def cmd_skills(st: ReplState) -> None:
    c = st.console
    all_skills = await st.host.runtime.sources.list_skills()
    plan = await st.host.runtime.preflight(st.context(""))
    hidden = dict(plan.hidden_skills)
    loaded = st.adapter.loaded_skills(st.session_id)
    for m in all_skills:
        reqs = f" requires={list(m.requires)}" if m.requires else ""
        if m.name in hidden:
            c.print(f"[red]hidden[/red]  {m.name}{reqs}  [dim]{escape(hidden[m.name])}[/dim]")
        else:
            mark = "[green]loaded[/green]" if m.name in loaded else "visible"
            c.print(f"{mark}  {m.name}{reqs}  [dim]{escape(m.description[:70])}[/dim]")
    if plan.halted:
        c.print(f"[red]preconditions halt: {escape('; '.join(plan.halt_reasons))}[/red]")


async def cmd_approvals(st: ReplState) -> None:
    items = await st.approvals.list_for_session(st.session_id)
    if not items:
        st.console.print("[dim]no approvals[/dim]")
    for a in items:
        note = f" note={a.note}" if a.note else ""
        st.console.print(f"{a.id}  {a.state.value}  skill={a.skill} gate={a.gate}{note}")


async def cmd_decide(st: ReplState, args: list[str], granted: bool) -> None:
    if not args:
        st.console.print("usage: /approve|/reject <id> [note]")
        return
    try:
        a = await rbac.decide(
            st.approvals,
            args[0],
            st.principal,
            granted=granted,
            hierarchy=st.config.rbac.hierarchy(),
            note=" ".join(args[1:]) or None,
        )
    except rbac.ApprovalForbidden as e:
        st.console.print(f"[red]not allowed: {escape(str(e))}[/red]")
        return
    except (KeyError, ValueError) as e:
        st.console.print(f"[red]{escape(str(e))}[/red]")
        return
    st.console.print(f"{a.id} -> {a.state.value}")
    if granted:
        await run_turn(
            st,
            f"Approval was granted for: {a.skill}. Please retry what I asked before.",
            continuation=True,
        )


async def handle_command(st: ReplState, line: str) -> bool:
    """Returns False to quit."""
    cmd, *args = line.split()
    c = st.console
    if cmd in ("/quit", "/exit", "/q"):
        return False
    if cmd == "/help":
        c.print(HELP)
    elif cmd == "/skills":
        await cmd_skills(st)
    elif cmd == "/approvals":
        await cmd_approvals(st)
    elif cmd in ("/approve", "/reject"):
        await cmd_decide(st, args, cmd == "/approve")
    elif cmd == "/whoami":
        p = st.principal
        held = sorted(st.config.rbac.hierarchy().expand(p.roles))
        c.print(f"user={p.name or p.subject} roles={held} session={st.session_id}")
        c.print(f"policy allow={st.allow} deny={st.deny}")
    elif cmd == "/su":
        if not args:
            c.print("usage: /su <name> [roles,comma,separated]")
        else:
            roles = frozenset(r for r in (args[1] if len(args) > 1 else "").split(",") if r)
            st.principal = Principal(args[0], name=args[0], roles=roles)
            held = sorted(st.config.rbac.hierarchy().expand(roles))
            c.print(f"now acting as {args[0]} roles={held}")
    elif cmd == "/policy" and len(args) == 2 and args[0] in ("allow", "deny"):
        target = st.allow if args[0] == "allow" else st.deny
        if args[0] == "allow" and target == ["*"]:
            target.clear()
        target.append(args[1])
        c.print(f"policy allow={st.allow} deny={st.deny}")
    elif cmd == "/policy":
        c.print("usage: /policy allow|deny <glob>")
    elif cmd == "/new":
        await st.adapter.close_session(st.session_id)
        st.session_id = uuid.uuid4().hex[:12]
        st.requester = None
        c.print(f"[dim]new session {st.session_id}[/dim]")
    else:
        c.print(f"unknown command {escape(cmd)}; try /help")
    return True


async def repl(st: ReplState) -> None:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import InMemoryHistory

    session: PromptSession[str] = PromptSession(history=InMemoryHistory())
    st.console.print(f"[bold]hollow[/bold] session {st.session_id} as {_who(st.principal)}. /help")
    try:
        while True:
            try:
                line = (await session.prompt_async("hollow> ")).strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not line:
                continue
            if line.startswith("/"):
                if not await handle_command(st, line):
                    break
            else:
                await run_turn(st, line)
    finally:
        await st.host.aclose()
        await st.stores.aclose()


def _who(p) -> str:
    return p.name or p.subject


def main(argv: Sequence[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="hollow", description="hollow agent REPL")
    ap.add_argument("--config", default="hollow.yaml")
    ap.add_argument("--user", default=getpass.getuser())
    ap.add_argument("--roles", default="", help="comma-separated roles, e.g. oncall,dev")
    ap.add_argument("--model", default=None)
    ap.add_argument("--no-router", action="store_true")
    ap.add_argument(
        "--session",
        default=None,
        help="resume this session id (persistent only with HOLLOW_DATABASE_URL)",
    )
    ns = ap.parse_args(argv)
    if not Path(ns.config).exists():
        print(f"note: {ns.config} not found, using defaults", file=sys.stderr)

    async def go() -> None:
        st = await build_state(
            ns.config,
            user=ns.user,
            roles=[r for r in ns.roles.split(",") if r],
            model=ns.model,
            no_router=ns.no_router,
            console=Console(),
            session_id=ns.session,
        )
        await repl(st)

    asyncio.run(go())


if __name__ == "__main__":
    main()
