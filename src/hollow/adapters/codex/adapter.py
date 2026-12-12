"""CodexAdapter: runs hollow requests on `codex app-server` (OpenAI Codex).

Enforcement is hollow's MCP gateway, the same one the Claude adapter uses: Codex is configured
with the gateway's endpoints as its only MCP servers and carries the per-turn capability token
(an environment variable read by `bearer_token_env_var`). The gateway lists every tool, refuses
calls whose skill is not loaded, offers `load_skill`, gates tool calls and keeps the ledger.
Codex's own skill discovery is switched off (see config.py), so the gateway `load_skill` tool is
the only way to load a skill. Codex's built-in shell and patch tools are off by default; when
enabled, their approval requests are answered by `BuiltinGuard` through the same gate engine.

One `codex app-server` process per hollow turn: nothing is warm, so the adapter keeps no state
beyond the hollow-session -> Codex thread id (stored in `SessionRecord.harness`) and works the
same cold or warm. A pending approval ends the turn (Codex has no deferral and no MCP tasks);
when it is decided the host starts a continuation turn, which resumes the thread by id.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from hollow.adapters.codex import protocol as proto
from hollow.adapters.codex.config import (
    CodexSettings,
    app_server_argv,
    app_server_env,
    write_config,
)
from hollow.adapters.codex.guard import BuiltinGuard, Verdicted
from hollow.adapters.codex.profile import CODEX_PROFILE, PATCH_TOOL, SHELL_TOOL
from hollow.core.gates import GateEngine
from hollow.core.ledger import SessionLedger
from hollow.core.runtime import halted_data
from hollow.core.types import (
    CapabilityLedger,
    HollowEvent,
    LedgerStore,
    Plan,
    SessionStore,
    SkillManifest,
    ToolCall,
)
from hollow.gateway import SKILLS as SKILLS_SERVER
from hollow.gateway import LiveTurn
from hollow.policy.history import HistoryRecorder

log = logging.getLogger(__name__)

DEFAULT_BASE_PROMPT = Path(__file__).resolve().parent / "base.md"
HARNESS_KEY = "codex_thread"  # SessionRecord.harness key: hollow session -> Codex thread id
DEFAULT_CODEX_HOME = Path(".state/codex")

Spawner = Callable[[Sequence[str], Mapping[str, str], Path], Awaitable[proto.Transport]]


async def spawn_process(argv: Sequence[str], env: Mapping[str, str], cwd: Path):
    return await proto.ProcessTransport.spawn(argv, env=env, cwd=cwd)


def default_ledger(base_tools: Sequence[str]) -> SessionLedger:
    return SessionLedger(base_tools, extractors=CODEX_PROFILE.extractors)


class _Turn:
    """Everything one in-flight turn owns."""

    def __init__(self, plan: Plan, workspace: Path):
        self.plan = plan
        self.workspace = workspace
        self.queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.items: dict[str, Mapping[str, Any]] = {}  # itemId -> started item (file changes)
        self.announced: set[str] = set()  # tool_use already emitted
        self.accepted: dict[str, list[ToolCall]] = {}  # itemId -> built-in calls hollow accepted
        self.halted: list[str] | None = None
        self.usage: Any = None
        self.peer: proto.AppServerPeer | None = None
        self.interrupted = False
        self.error_sent = False

    def emit(self, type_: str, **data: Any) -> None:
        req = self.plan.request
        self.queue.put_nowait(("event", HollowEvent(type_, req.session_id, req.request_id, data)))  # type: ignore[arg-type]


class CodexAdapter:
    name = "codex"
    profile = CODEX_PROFILE

    def __init__(
        self,
        engine: GateEngine,
        *,
        settings: CodexSettings | None = None,
        base_tools: Sequence[str] | None = None,
        base_prompt: str | Path | None = None,
        ledger_factory: Callable[[Sequence[str]], CapabilityLedger] = default_ledger,
        spawner: Spawner = spawn_process,
        sessions: SessionStore | None = None,
        ledgers: LedgerStore | None = None,
        turn_timeout_s: float = 900.0,
        rpc_timeout_s: float = 60.0,
    ):
        self.engine = engine
        self.settings = settings or CodexSettings(DEFAULT_CODEX_HOME.resolve())
        self.base_tools = tuple(CODEX_PROFILE.base_tools if base_tools is None else base_tools)
        if base_prompt is None:
            base_prompt = DEFAULT_BASE_PROMPT
        self.base_prompt = (
            base_prompt
            if isinstance(base_prompt, str) and "\n" in base_prompt
            else Path(base_prompt).read_text()
        )
        self.ledger_factory = ledger_factory
        self.spawner = spawner
        self.sessions = sessions
        self.ledgers = ledgers
        self.turn_timeout_s = turn_timeout_s
        self.rpc_timeout_s = rpc_timeout_s
        self._threads: dict[str, str] = {}  # hollow session -> Codex thread id
        self._turns: dict[str, _Turn] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.history: HistoryRecorder | None = None  # bind_history

    @classmethod
    def from_config(cls, config: Any, engine: GateEngine, **overrides: Any) -> CodexAdapter:
        """Build from HollowConfig. `harness.codex` keys: model, shell (off | read-only),
        home, bin, base_prompt, base_instructions, turn_timeout_s. Env: HOLLOW_CODEX_MODEL,
        HOLLOW_CODEX_HOME, HOLLOW_CODEX_BIN."""
        h = dict(dict(config.harness).get("codex") or {})
        home = os.environ.get("HOLLOW_CODEX_HOME") or h.get("home") or DEFAULT_CODEX_HOME
        model = (
            overrides.pop("model", None) or os.environ.get("HOLLOW_CODEX_MODEL") or h.get("model")
        )
        settings = CodexSettings(
            codex_home=Path(home).resolve(),
            bin=h.get("bin", "codex"),
            model=model,
            shell=h.get("shell", "off"),
            base_instructions=h.get("base_instructions"),
            extra_config=h.get("config") or {},
        )
        kw: dict[str, Any] = dict(
            settings=settings,
            base_tools=config.base_tools,
            base_prompt=h.get("base_prompt"),
            turn_timeout_s=float(h.get("turn_timeout_s", 900.0)),
        )
        kw.update(overrides)
        return cls(engine, **kw)

    def bind_stores(self, stores: Any) -> None:
        self.sessions = stores.sessions
        self.ledgers = stores.ledgers

    def bind_history(self, recorder: Any) -> None:
        """Let the built-in guard write the event history (docs/policy-dogwood.md); None is off."""
        self.history = recorder

    def factory(self, plan: Plan) -> CodexAdapter:
        return self

    async def close_session(self, session_id: str) -> None:
        turn = self._turns.get(session_id)
        if turn is not None and turn.peer is not None:
            await turn.peer.close()

    async def aclose(self) -> None:
        for sid in list(self._turns):
            await self.close_session(sid)

    def thread_id(self, session_id: str) -> str | None:
        return self._threads.get(session_id)

    def live_turn(self, session_id: str) -> LiveTurn | None:
        """The running turn, lent to the gateway (user token, event stream)."""
        t = self._turns.get(session_id)
        return LiveTurn(t.plan.request, t.emit, t.workspace) if t is not None else None

    # -- instructions ---------------------------------------------------------------------

    def developer_instructions(self, plan: Plan) -> str:
        parts = [self.base_prompt.rstrip()]
        if plan.visible_skills:
            lines = [
                "## Available skills",
                "",
                "Load a skill with the `load_skill` tool (MCP server `skills`) before using what "
                "it provides. Its tools are refused until it is loaded.",
                "",
            ]
            lines += [f"- {m.name}: {_oneline(m.description)}" for m in plan.visible_skills]
            parts.append("\n".join(lines))
        else:
            parts.append("## Available skills\n\nNo skills are available in this session.")
        return "\n\n".join(parts) + "\n"

    @staticmethod
    def turn_text(plan: Plan) -> str:
        notes = [n for n in plan.context_notes if n]
        if not notes:
            return plan.request.prompt
        block = "\n".join(f"- {n}" for n in notes)
        return f"[hollow notes for this turn]\n{block}\n[end of notes]\n\n{plan.request.prompt}"

    # -- run ------------------------------------------------------------------------------

    async def run(self, plan: Plan, workspace: Path) -> AsyncIterator[HollowEvent]:
        req = plan.request

        def ev(type_: Any, **data: Any) -> HollowEvent:
            return HollowEvent(type_, req.session_id, req.request_id, data)

        if plan.halted:
            yield ev("halted", **halted_data(plan.halt_reasons, plan.decisions))
            yield ev("done", halted=True)
            return
        lock = self._locks.setdefault(req.session_id, asyncio.Lock())
        async with lock:
            turn = _Turn(plan, workspace)
            self._turns[req.session_id] = turn
            try:
                async for e in self._run_turn(turn, ev):
                    yield e
            except Exception as e:
                log.exception("codex run failed")
                yield ev("error", message=f"{type(e).__name__}: {e}")
                yield ev("done", error=True)
            finally:
                self._turns.pop(req.session_id, None)
                if turn.peer is not None:
                    await turn.peer.close()

    async def _run_turn(self, turn: _Turn, ev: Callable[..., HollowEvent]):
        plan, req = turn.plan, turn.plan.request
        s = self.settings
        gw = req.extra.get("gateway") or {}
        servers = [*dict.fromkeys(gw.get("servers") or ()), SKILLS_SERVER] if gw else []
        if gw:
            await asyncio.to_thread(write_config, s, gw["base_url"], servers)
        turn.workspace.mkdir(parents=True, exist_ok=True)
        transport = await self.spawner(
            app_server_argv(s), app_server_env(s, gw.get("token")), turn.workspace
        )
        peer = turn.peer = proto.AppServerPeer(
            transport, lambda k, p: turn.queue.put_nowait((k, p))
        )
        peer.start()
        rpc = self.rpc_timeout_s

        init = await peer.request(
            proto.INITIALIZE,
            {"clientInfo": {"name": "hollow", "title": None, "version": "0"}, "capabilities": None},
            deadline_s=rpc,
        )
        await peer.notify(proto.INITIALIZED)
        _check_version(init)

        acct = await peer.request(proto.ACCOUNT_READ, {"refreshToken": False}, deadline_s=rpc)
        if not (acct or {}).get("account"):
            yield ev(
                "error",
                message=(
                    f"Codex is not logged in for hollow. Run: CODEX_HOME={s.codex_home} codex login"
                ),
            )
            yield ev("done", error=True)
            return

        skills = await peer.request(
            proto.SKILLS_LIST, {"cwds": [str(turn.workspace)], "forceReload": True}, deadline_s=rpc
        )
        native = sorted(
            sk["name"]
            for entry in (skills or {}).get("data", [])
            for sk in entry.get("skills", [])
            if sk.get("enabled", True)
        )
        if native:
            yield ev(
                "error",
                message=(
                    "Codex has native skills enabled ("
                    + ", ".join(native)
                    + "); hollow loads skills only through its gateway. Refusing to run."
                ),
            )
            yield ev("done", error=True)
            return

        thread_id, note = await self._open_thread(turn, peer, ev)
        if note is not None:
            yield note
        turn.thread_id = thread_id
        await self._persist(req.session_id, thread_id)

        started = await peer.request(
            proto.TURN_START,
            {
                "threadId": thread_id,
                "input": [{"type": "text", "text": self.turn_text(plan), "text_elements": []}],
            },
            deadline_s=rpc,
        )
        turn.turn_id = (started.get("turn") or {}).get("id")

        async for e in self._drain(turn, ev):
            yield e

    async def _open_thread(
        self, turn: _Turn, peer: proto.AppServerPeer, ev: Callable[..., HollowEvent]
    ) -> tuple[str, HollowEvent | None]:
        plan, req = turn.plan, turn.plan.request
        s = self.settings
        params: dict[str, Any] = {
            "cwd": str(turn.workspace),
            "approvalPolicy": "on-request",
            "developerInstructions": self.developer_instructions(plan),
        }
        if s.model:
            params["model"] = s.model
        if s.base_instructions:
            params["baseInstructions"] = s.base_instructions
        stored = self._threads.get(req.session_id) or (req.extra.get("harness") or {}).get(
            HARNESS_KEY
        )
        note = None
        if stored:
            try:
                res = await peer.request(
                    proto.THREAD_RESUME,
                    {**params, "threadId": stored, "sandbox": "read-only", "excludeTurns": True},
                    deadline_s=self.rpc_timeout_s,
                )
                return res["thread"]["id"], None
            except proto.RpcError as e:
                log.warning("could not resume codex thread for %s: %s", req.session_id, e)
                note = ev(
                    "text",
                    text=(
                        "The earlier Codex conversation could not be resumed; this turn starts "
                        "a new one without its history."
                    ),
                    system=True,
                )
        res = await peer.request(
            proto.THREAD_START,
            {**params, "sandbox": "read-only", "serviceName": "hollow", "ephemeral": False},
            deadline_s=self.rpc_timeout_s,
        )
        return res["thread"]["id"], note

    async def _persist(self, sid: str, thread_id: str) -> None:
        if self._threads.get(sid) == thread_id:
            return
        self._threads[sid] = thread_id
        if self.sessions is None:
            return
        try:
            await self.sessions.set_harness(sid, HARNESS_KEY, thread_id)
        except Exception:
            log.exception("could not store the Codex thread id for %s", sid)

    # -- event loop -----------------------------------------------------------------------

    async def _drain(self, turn: _Turn, ev: Callable[..., HollowEvent]):
        guard = await self._guard(turn)
        deadline = time.monotonic() + self.turn_timeout_s
        done_sent = False
        while True:
            try:
                async with asyncio.timeout(max(deadline - time.monotonic(), 0.001)):
                    kind, item = await turn.queue.get()
            except TimeoutError:
                await self._interrupt(turn)
                yield ev("error", message=f"Codex turn timed out after {self.turn_timeout_s:.0f}s")
                yield ev("done", error=True)
                return
            if kind == "event":
                if item.type == "halted":
                    turn.halted = list(item.data.get("reasons") or [])
                    await self._interrupt(turn)
                yield item
            elif kind == "request":
                async for e in self._answer(turn, guard, item, ev):
                    yield e
            elif kind == "notification":
                await self._record_result(turn, item["method"], item["params"])
                for e in self._map(turn, item["method"], item["params"], ev):
                    done_sent = done_sent or e.type == "done"
                    yield e
                if done_sent:
                    break
            else:  # eof
                yield ev("error", message="the Codex app-server exited before the turn finished")
                yield ev("done", error=True)
                return
        # events the gateway emitted while the turn was finishing
        while not turn.queue.empty():
            kind, item = turn.queue.get_nowait()
            if kind == "event":
                yield item

    async def _record_result(self, turn: _Turn, method: str, p: Mapping[str, Any]) -> None:
        """A built-in hollow accepted has finished: a `response` (or an `error`) row per call.
        MCP tool calls are the gateway's to record, and anything hollow did not accept (not in
        `turn.accepted`) has no request row to close."""
        if method != proto.N_ITEM_COMPLETED or self.history is None:
            return
        item = p.get("item") or {}
        if item.get("type") not in ("commandExecution", "fileChange"):
            return
        calls = turn.accepted.pop(str(item.get("id", "")), None)
        if not calls:
            return
        ok = not _result_of(item)["is_error"]
        for call in calls:
            try:
                await self.history.record_result(turn.plan.request, call, ok=ok)
            except Exception:
                log.exception("could not record the result of %s", call.name)

    async def _interrupt(self, turn: _Turn) -> None:
        if turn.interrupted or turn.peer is None or not turn.thread_id or not turn.turn_id:
            return
        turn.interrupted = True
        with contextlib.suppress(Exception):
            await turn.peer.request(
                proto.TURN_INTERRUPT,
                {"threadId": turn.thread_id, "turnId": turn.turn_id},
                deadline_s=10,
            )

    async def _guard(self, turn: _Turn) -> BuiltinGuard:
        plan = turn.plan
        visible = {m.name: m for m in plan.visible_skills}
        return BuiltinGuard(
            self.engine,
            plan.request,
            await self._ledger(plan.request.session_id, visible),
            visible,
            turn.emit,
            turn.workspace,
            shell_enabled=self.settings.shell != "off",
            history=self.history,
        )

    async def _ledger(self, sid: str, visible: Mapping[str, SkillManifest]) -> CapabilityLedger:
        """The session's durable ledger as the gateway reads it (skills it unlocked this turn
        included): rebuilt for each approval request."""
        ledger = self.ledger_factory(self.base_tools)
        if self.ledgers is None:
            return ledger
        for e in await self.ledgers.load(sid):
            m = visible.get(e.skill)
            if m is None or (e.digest and m.digest and e.digest != m.digest):
                continue
            ledger.unlock(m)
        return ledger

    # -- server requests ------------------------------------------------------------------

    async def _answer(
        self,
        turn: _Turn,
        guard: BuiltinGuard,
        item: Mapping[str, Any],
        ev: Callable[..., HollowEvent],
    ):
        peer = turn.peer
        assert peer is not None
        rid, method, p = item["id"], item["method"], item["params"]
        try:
            if method in (proto.REQ_COMMAND_APPROVAL, proto.REQ_FILE_APPROVAL):
                # a fresh ledger: `load_skill` may have run since the turn began
                guard.ledger = await self._ledger(turn.plan.request.session_id, guard.visible)
                if method == proto.REQ_COMMAND_APPROVAL:
                    v = await guard.command(p.get("command"))
                else:
                    v = await guard.patch(_changed_paths(turn.items.get(p.get("itemId", ""))))
                if v.allow and v.calls and p.get("itemId"):
                    turn.accepted[str(p["itemId"])] = v.calls
                await peer.respond(rid, {"decision": "accept" if v.allow else "decline"})
                for e in self._declined(v, ev):
                    yield e
            elif method == proto.REQ_PERMISSIONS:
                await peer.respond(rid, {"permissions": {}, "scope": "turn"})
            elif method == proto.REQ_USER_INPUT:
                await peer.respond(rid, {"answers": {}})
            elif method == proto.REQ_ELICITATION:
                ok = _is_gateway_tool_approval(p, turn.plan.request.extra.get("gateway"))
                await peer.respond(
                    rid, {"action": "accept" if ok else "decline", "content": None, "_meta": None}
                )
            elif method == proto.REQ_DYNAMIC_TOOL:
                await peer.respond(rid, {"contentItems": [], "success": False})
            elif method in (proto.REQ_LEGACY_EXEC, proto.REQ_LEGACY_PATCH):
                await peer.respond(rid, {"decision": {"denied": {"rejection": "not available"}}})
            else:
                await peer.respond_error(rid, proto.METHOD_NOT_FOUND, f"unsupported: {method}")
        except Exception as e:
            log.exception("could not answer codex request %s", method)
            with contextlib.suppress(Exception):
                await peer.respond_error(rid, proto.INTERNAL_ERROR, type(e).__name__)

    @staticmethod
    def _declined(v: Verdicted, ev: Callable[..., HollowEvent]) -> list[HollowEvent]:
        if v.allow or not v.reason:
            return []
        return [ev("text", text=v.reason, system=True)]

    # -- notifications -> hollow events ---------------------------------------------------

    def _map(
        self, turn: _Turn, method: str, p: Mapping[str, Any], ev: Callable[..., HollowEvent]
    ) -> list[HollowEvent]:
        if p.get("threadId") not in (None, turn.thread_id):
            return []  # another thread (a sub-agent)
        naming = CODEX_PROFILE.naming
        out: list[HollowEvent] = []
        if method in (proto.N_ITEM_STARTED, proto.N_ITEM_COMPLETED):
            item = p.get("item") or {}
            kind, iid = item.get("type"), str(item.get("id", ""))
            done = method == proto.N_ITEM_COMPLETED
            if kind == "agentMessage":
                if done and item.get("text"):
                    out.append(ev("text", text=item["text"]))
                return out
            use: tuple[str, dict[str, Any]] | None = None
            if kind == "mcpToolCall":
                use = (naming.full(item["server"], item["tool"]), _args(item.get("arguments")))
            elif kind == "commandExecution":
                use = (SHELL_TOOL, {"command": item.get("command", "")})
            elif kind == "fileChange":
                turn.items[iid] = item
                use = (PATCH_TOOL, {"file_path": ", ".join(_changed_paths(item))})
            if use is None:
                return out
            if iid not in turn.announced:
                turn.announced.add(iid)
                out.append(ev("tool_use", id=iid, name=use[0], input=use[1]))
            if done:
                out.append(ev("tool_result", tool_use_id=iid, **_result_of(item)))
        elif method == proto.N_TURN_COMPLETED:
            t = p.get("turn") or {}
            if turn.turn_id and t.get("id") not in (None, turn.turn_id):
                return out
            status = t.get("status")
            halted = turn.halted is not None
            if status == "failed" and not halted and not turn.error_sent:
                msg = (t.get("error") or {}).get("message") or "the Codex turn failed"
                out.append(ev("error", message=msg))
            out.append(
                ev(
                    "done",
                    halted=halted,
                    subtype=status,
                    is_error=status == "failed" and not halted,
                    duration_ms=t.get("durationMs"),
                    usage=turn.usage,
                    codex_thread_id=turn.thread_id,
                )
            )
        elif method == "thread/tokenUsage/updated":
            turn.usage = p.get("tokenUsage")
        elif method == proto.N_ERROR and not p.get("willRetry") and not turn.error_sent:
            turn.error_sent = True
            msg = (p.get("error") or {}).get("message") or "Codex reported an error"
            out.append(ev("error", message=msg))
        elif method == "mcpServer/startupStatus/updated" and p.get("status") == "failed":
            log.warning("codex could not start MCP server %s", p.get("name"))
            out.append(
                ev(
                    "text",
                    text=f"The gateway server '{p.get('name')}' could not be reached from Codex.",
                    system=True,
                )
            )
        return out


# -- helpers ------------------------------------------------------------------------------


def _oneline(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _args(v: Any) -> dict[str, Any]:
    return dict(v) if isinstance(v, Mapping) else {}


def _changed_paths(item: Mapping[str, Any] | None) -> list[str]:
    if not item:
        return []
    return [c["path"] for c in item.get("changes") or () if isinstance(c.get("path"), str)]


def _result_of(item: Mapping[str, Any]) -> dict[str, Any]:
    if item["type"] == "mcpToolCall":
        res = item.get("result") or {}
        err = item.get("error")
        blocks = res.get("content") or ()
        texts = [c.get("text", "") if isinstance(c, Mapping) else str(c) for c in blocks]
        if err:
            texts.append(err.get("message", ""))
        return {
            "content": "\n".join(t for t in texts if t),
            "is_error": item.get("status") == "failed" or bool(err),
        }
    if item["type"] == "commandExecution":
        return {
            "content": item.get("aggregatedOutput") or "",
            "is_error": item.get("status") in ("failed", "declined") or bool(item.get("exitCode")),
        }
    return {"content": "", "is_error": item.get("status") in ("failed", "declined")}


def _is_gateway_tool_approval(p: Mapping[str, Any], gw: Mapping[str, Any] | None) -> bool:
    """Codex's own "may I call this MCP tool" prompt for a gateway server. The gateway is the
    enforcement point for those tools, so it is accepted; any other elicitation is declined."""
    servers = set((gw or {}).get("servers") or ()) | {SKILLS_SERVER}
    meta = p.get("_meta") or {}
    return p.get("serverName") in servers and meta.get("codex_approval_kind") == "mcp_tool_call"


def _check_version(init: Mapping[str, Any] | None) -> None:
    ua = str((init or {}).get("userAgent", ""))
    m = re.search(r"/(\d+\.\d+\.\d+)", ua)
    if m and m.group(1) != proto.PINNED_CODEX_VERSION:
        log.warning(
            "codex app-server is %s; the adapter was written against %s",
            m.group(1),
            proto.PINNED_CODEX_VERSION,
        )
