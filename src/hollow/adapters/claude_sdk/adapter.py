"""ClaudeSDKAdapter: runs hollow requests on the Claude Agent SDK.

One long-lived adapter object serves N concurrent sessions (state is keyed by session id; no
module globals). Each session keeps a ClaudeSDKClient alive across turns, so the model keeps
context; the client is rebuilt (with `resume`) only if the visible skill set changes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from hollow.adapters.claude_sdk.hooks import HookLogic
from hollow.adapters.claude_sdk.profile import CLAUDE_PROFILE
from hollow.adapters.claude_sdk.session import SessionState
from hollow.adapters.claude_sdk.transcripts import ClaudeTranscriptBridge
from hollow.core.gates import GateEngine
from hollow.core.ledger import SessionLedger
from hollow.core.loading import entry_for
from hollow.core.runtime import halted_data
from hollow.core.skills import mcp_servers_of
from hollow.core.types import (
    CapabilityLedger,
    HollowEvent,
    LedgerStore,
    Plan,
    SessionStore,
    TranscriptStore,
)
from hollow.gateway import SKILLS as SKILLS_SERVER
from hollow.gateway import LiveTurn, peek_expiry

log = logging.getLogger(__name__)

DEFAULT_BASE_PROMPT = Path(__file__).resolve().parent.parent / "prompts" / "base.md"
DEFAULT_BASE_TOOLS = CLAUDE_PROFILE.base_tools
_TOOL_NAME = re.compile(r"^([A-Za-z0-9_*.\-]+)")
_END = object()
HARNESS_KEY = "claude_sdk_session"  # SessionRecord.harness key: hollow session -> SDK session id


def tool_names(patterns: Sequence[str]) -> list[str]:
    """`Bash(git:*)` -> `Bash`. Wildcard tool names (mcp__x__*) cannot be listed, so skipped."""
    out: list[str] = []
    for p in patterns:
        m = _TOOL_NAME.match(p.strip())
        # mcp__* are not built-in tools: `--tools` only takes built-ins (the gateway serves MCP)
        if (
            m
            and "*" not in m.group(1)
            and not CLAUDE_PROFILE.naming.is_mcp(m.group(1))
            and m.group(1) not in out
        ):
            out.append(m.group(1))
    return out


async def _deny_fallthrough(tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
    return PermissionResultDeny(
        message=(
            f"hollow: '{tool_name}' was not approved by a gate (the call fell through to the "
            "permission flow, which always denies). Tell the user it is not available yet."
        )
    )


def default_ledger(base_tools: Sequence[str]) -> SessionLedger:
    return SessionLedger(base_tools, extractors=CLAUDE_PROFILE.extractors)


class ClaudeSDKAdapter:
    name = "claude_sdk"
    #: naming/tool conventions core and the gateway use for this harness
    profile = CLAUDE_PROFILE

    def __init__(
        self,
        engine: GateEngine,
        *,
        base_tools: Sequence[str] | None = None,
        base_prompt: str | Path | None = None,
        model: str | None = None,
        cli_path: str | Path | None = None,
        precondition_gates: Sequence[str] = (),
        skills_subdir: str = ".claude/skills",
        ledger_factory: Callable[[Sequence[str]], CapabilityLedger] = default_ledger,
        confine_files: bool = True,
        extra_read_roots: Sequence[Path] = (),
        permission_mode: str = "default",
        max_turns: int | None = None,
        sdk_options: Mapping[str, Any] | None = None,
        resume_ids: Mapping[str, str] | None = None,
        transcripts: TranscriptStore | None = None,
        sessions: SessionStore | None = None,
        ledgers: LedgerStore | None = None,
        idle_ttl_s: float = 1800.0,
        defer_pending: bool = True,
    ):
        self.engine = engine
        skill_tool = CLAUDE_PROFILE.skill_tool or "Skill"
        self.base_tools = tuple(
            dict.fromkeys((skill_tool, *(DEFAULT_BASE_TOOLS if base_tools is None else base_tools)))
        )
        if base_prompt is None:
            base_prompt = DEFAULT_BASE_PROMPT
        self.base_prompt = (
            base_prompt
            if isinstance(base_prompt, str) and "\n" in base_prompt
            else Path(base_prompt).read_text()
        )
        self.model = model
        self.cli_path = cli_path or os.environ.get("HOLLOW_CLAUDE_CLI")
        self.precondition_gates = tuple(precondition_gates)
        self.skills_subdir = skills_subdir
        self.ledger_factory = ledger_factory
        self.confine_files = confine_files
        self.extra_read_roots = tuple(extra_read_roots)
        self.permission_mode = permission_mode
        self.max_turns = max_turns
        self.sdk_options = dict(sdk_options or {})
        self._sessions: dict[str, SessionState] = {}
        self._resume: dict[str, str] = dict(resume_ids or {})
        self.transcripts = transcripts
        self.sessions = sessions
        self.ledgers = ledgers
        self.history: Any = None  # hollow.policy.history.HistoryRecorder (bind_history)
        self.idle_ttl_s = idle_ttl_s
        self.defer_pending = defer_pending
        self._persisted: dict[str, str] = {}  # hollow session -> sdk id already stored

    @classmethod
    def from_config(cls, config: Any, engine: GateEngine, **overrides: Any) -> ClaudeSDKAdapter:
        """Build from HollowConfig; `config.harness` keys: model, base_prompt, cli_path,
        confine_files, extra_read_roots, permission_mode, max_turns, sdk_options."""
        h = dict(config.harness)
        kw: dict[str, Any] = dict(
            base_tools=config.base_tools,
            precondition_gates=config.preconditions,
            skills_subdir=config.skills_subdir,
            model=h.get("model"),
            base_prompt=h.get("base_prompt"),
            cli_path=h.get("cli_path"),
            confine_files=h.get("confine_files", True),
            extra_read_roots=[Path(p) for p in h.get("extra_read_roots", [])],
            permission_mode=h.get("permission_mode", "default"),
            max_turns=h.get("max_turns"),
            sdk_options=h.get("sdk_options"),
            defer_pending=h.get("defer_pending", True),
        )
        kw.update(overrides)
        return cls(engine, **kw)

    def bind_stores(self, stores: Any) -> None:
        """Back the SDK's transcripts and the hollow->SDK session id mapping with the stores."""
        self.transcripts = stores.transcripts
        self.sessions = stores.sessions
        self.ledgers = stores.ledgers

    def bind_history(self, recorder: Any) -> None:
        """Let the hooks write the event history (docs/policy-dogwood.md); None turns it off."""
        self.history = recorder

    def has_session(self, session_id: str) -> bool:
        """Warm: this process holds state for the session (False means a cold rebuild)."""
        return session_id in self._sessions

    async def evict_idle(self, now: float | None = None) -> list[str]:
        """Drop clients/state of sessions idle longer than `idle_ttl_s` (never mid-turn). The
        conversation survives: it resumes from the stored transcript on the next turn."""
        now = time.monotonic() if now is None else now
        gone = [
            sid
            for sid, st in self._sessions.items()
            if not st.lock.locked() and now - st.last_used > self.idle_ttl_s
        ]
        for sid in gone:
            sdk_id = self._sessions[sid].sdk_session_id
            if sdk_id:
                self._resume[sid] = sdk_id  # one short string per evicted session
            await self.close_session(sid)
        return gone

    def factory(self, plan: Plan) -> ClaudeSDKAdapter:
        """AdapterFactory for HollowRuntime: one shared adapter serves every session."""
        return self

    # -- session registry ---------------------------------------------------------------

    def sdk_session_id(self, session_id: str) -> str | None:
        st = self._sessions.get(session_id)
        return (st.sdk_session_id if st else None) or self._resume.get(session_id)

    def set_resume(self, session_id: str, sdk_session_id: str) -> None:
        """Resume a stored SDK conversation the next time this session connects."""
        self._resume[session_id] = sdk_session_id

    def loaded_skills(self, session_id: str) -> set[str]:
        st = self._sessions.get(session_id)
        return set(st.loaded) if st else set()

    async def close_session(self, session_id: str) -> None:
        st = self._sessions.pop(session_id, None)
        if st is not None:
            await self._disconnect(st)

    async def aclose(self) -> None:
        for sid in list(self._sessions):
            await self.close_session(sid)

    @staticmethod
    async def _disconnect(st: SessionState) -> None:
        client, st.client, st.signature = st.client, None, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.disconnect()

    def _state(self, plan: Plan, workspace: Path) -> SessionState:
        sid = plan.request.session_id
        st = self._sessions.get(sid)
        if st is None:
            st = SessionState(
                session_id=sid,
                workspace=workspace,
                skills_dir=workspace / self.skills_subdir,
                ledger=self.ledger_factory(self.base_tools),
                ledgers=self.ledgers,
                sdk_session_id=self._resume.get(sid)
                or (plan.request.extra.get("harness") or {}).get(HARNESS_KEY),
            )
            self._sessions[sid] = st
        return st

    # -- MCP gateway ----------------------------------------------------------------------

    def live_turn(self, session_id: str) -> LiveTurn | None:
        """LiveTurns for the gateway: the running turn of a warm session, else None (cold, or
        between turns). The gateway does not need it (it serves cold sessions from the stores);
        it only borrows the turn's request context (user token) and event stream."""
        st = self._sessions.get(session_id)
        if st is None or st.plan is None or not st.lock.locked():
            return None
        return LiveTurn(st.plan.request, st.emit, st.workspace)

    @staticmethod
    def mcp_server_names(plan: Plan) -> list[str]:
        """Gateway servers to register: those named by VISIBLE skills (`hollow-mcp`) that are
        configured, plus the built-in `skills` server. Empty without a gateway (no host)."""
        gw = plan.request.extra.get("gateway")
        if not gw:
            return []
        configured = set(gw.get("servers") or ())
        names: list[str] = []
        for m in plan.visible_skills:
            for n in mcp_servers_of(m):
                if n in configured and n not in names:
                    names.append(n)
        return [*names, SKILLS_SERVER]

    def mcp_config(self, plan: Plan) -> dict[str, Any]:
        gw = plan.request.extra.get("gateway")
        if not gw:
            return {}
        auth = {"Authorization": f"Bearer {gw['token']}"}
        return {
            n: {"type": "http", "url": f"{gw['base_url']}/mcp/{n}", "headers": dict(auth)}
            for n in self.mcp_server_names(plan)
        }

    # -- options ------------------------------------------------------------------------

    def tools_for(self, plan: Plan) -> list[str]:
        """base tools plus every tool any visible skill could unlock (the hooks gate use)."""
        names = list(self.base_tools)
        for m in plan.visible_skills:
            names += [t for t in tool_names(m.allowed_tools) if t not in names]
        return names

    def build_options(self, st: SessionState, plan: Plan, hooks: HookLogic) -> ClaudeAgentOptions:
        st.workspace.mkdir(parents=True, exist_ok=True)
        kw: dict[str, Any] = dict(
            cwd=st.workspace,
            tools=self.tools_for(plan),  # must include "Skill" or the tool is absent
            skills=[m.name for m in plan.visible_skills],  # hides the CLI's bundled skills
            setting_sources=["project"],  # never ~/.claude; project = the session workspace
            strict_mcp_config=True,  # no claude.ai connectors / user MCP servers
            system_prompt=self.base_prompt,
            permission_mode=self.permission_mode,
            hooks={
                "PreToolUse": [HookMatcher(matcher=None, hooks=[hooks.pre_tool_use])],
                "UserPromptSubmit": [HookMatcher(matcher=None, hooks=[hooks.user_prompt_submit])],
            },
            env={"CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "1"},
            # Anything the PreToolUse hook did not decide falls through to the permission flow;
            # a `defer` the CLI ignores (it falls through, e.g. with several tool calls in one
            # turn on some versions) must end as a DENY, never an allow.
            can_use_tool=_deny_fallthrough,
        )
        if self.history is not None:
            # Event history for Dogwood gates: what a built-in tool did (MCP tools are recorded
            # by the gateway). Not registered at all when history is off.
            kw["hooks"]["PostToolUse"] = [HookMatcher(matcher=None, hooks=[hooks.post_tool_use])]
            kw["hooks"]["PostToolUseFailure"] = [
                HookMatcher(matcher=None, hooks=[hooks.post_tool_failure])
            ]
        mcp = self.mcp_config(plan)
        if mcp:
            kw["mcp_servers"] = mcp
            kw["allowed_tools"] = [f"mcp__{n}" for n in mcp]  # whole-server auto-approve; the
            # PreToolUse hook, the ledger and the gateway are the enforcement, not the prompt
        if self.transcripts is not None:
            kw["session_store"] = ClaudeTranscriptBridge(self.transcripts, st.session_id)
        if self.model:
            kw["model"] = self.model
        if self.cli_path:
            kw["cli_path"] = self.cli_path
        if self.max_turns:
            kw["max_turns"] = self.max_turns
        if st.sdk_session_id:
            kw["resume"] = st.sdk_session_id
        opts = dict(self.sdk_options)
        kw["env"] = {**kw["env"], **opts.pop("env", {})}
        kw.update(opts)
        return ClaudeAgentOptions(**kw)

    def _hooks(self, st: SessionState) -> HookLogic:
        return HookLogic(
            st,
            self.engine,
            precondition_gates=self.precondition_gates,
            ledger_factory=self.ledger_factory,
            confine_files=self.confine_files,
            extra_roots=self.extra_read_roots,
            skills_subdir=self.skills_subdir,
            defer_pending=self.defer_pending,
            history=self.history,
        )

    async def _ensure_client(self, st: SessionState, plan: Plan) -> ClaudeSDKClient:
        signature = (
            tuple(m.name for m in plan.visible_skills),
            tuple(self.tools_for(plan)),
            tuple(self.mcp_server_names(plan)),
        )
        if st.client is not None and st.signature == signature and not self._token_stale(st, plan):
            return st.client
        await self._disconnect(st)  # visible set changed: reconnect, keeping the conversation
        client = ClaudeSDKClient(self.build_options(st, plan, self._hooks(st)))
        await client.connect()
        st.client, st.signature = client, signature
        st.gateway_token = (plan.request.extra.get("gateway") or {}).get("token")
        st.interrupt = client.interrupt
        return client

    @staticmethod
    def _token_stale(st: SessionState, plan: Plan) -> bool:
        """The connected client carries the capability token it was started with (MCP headers are
        fixed at connect). Keep it across turns; reconnect (resume) only when it is about to
        expire. The gateway accepts any live turn of the token's session."""
        if st.gateway_token is None:
            return False
        exp = peek_expiry(st.gateway_token)
        return exp is not None and exp - time.time() < 300

    # -- run ----------------------------------------------------------------------------

    async def run(self, plan: Plan, workspace: Path) -> AsyncIterator[HollowEvent]:
        req = plan.request

        def ev(type_: Any, **data: Any) -> HollowEvent:
            return HollowEvent(type_, req.session_id, req.request_id, data)

        if plan.halted:
            yield ev("halted", **halted_data(plan.halt_reasons, plan.decisions))
            yield ev("done", halted=True)
            return

        await self.evict_idle()
        st = self._state(plan, workspace)
        async with st.lock:
            st.update_plan(plan)
            st.last_used = time.monotonic()
            await self._restore_loaded(st, req)
            while not st.queue.empty():  # stale events from a cancelled turn
                st.queue.get_nowait()
            reader: asyncio.Task[None] | None = None
            try:
                client = await self._ensure_client(st, plan)
                await client.query(req.prompt)
                reader = asyncio.create_task(self._pump(client, st))
                async for event in self._drain(st, ev):
                    yield event
                await self._persist_mapping(st)
                if st.halt_reasons is not None or st.deferred is not None:
                    # interrupted / deferred client: reconnect (resume) next turn
                    await self._disconnect(st)
            except Exception as e:
                log.exception("claude_sdk run failed")
                yield ev("error", message=f"{type(e).__name__}: {e}")
                await self._disconnect(st)
            finally:
                st.last_used = time.monotonic()
                if reader is not None and not reader.done():
                    reader.cancel()
                    await self._disconnect(st)  # abandoned mid-turn: drop the client

    @staticmethod
    async def _restore_loaded(st: SessionState, req: Any) -> None:
        """Cold start: re-unlock skills whose LOAD gates the runtime re-passed (and write the
        unlock through to the durable ledger, which the gateway reads)."""
        for name in req.extra.get("rehydrated_skills") or ():
            m = st.visible.get(name)
            if m is not None and name not in st.loaded:
                st.ledger.unlock(m)
                st.loaded.add(name)
                if st.ledgers is not None:
                    try:
                        await st.ledgers.record(st.session_id, req.principal.subject, entry_for(m))
                    except Exception:
                        log.exception("could not record the rehydrated skill %s", name)

    async def _persist_mapping(self, st: SessionState) -> None:
        sid, sdk_id = st.session_id, st.sdk_session_id
        if self.sessions is None or not sdk_id or self._persisted.get(sid) == sdk_id:
            return
        try:
            await self.sessions.set_harness(sid, HARNESS_KEY, sdk_id)
            self._persisted[sid] = sdk_id
        except Exception:
            log.exception("could not store the SDK session id for %s", sid)

    @staticmethod
    async def _pump(client: ClaudeSDKClient, st: SessionState) -> None:
        try:
            async for msg in client.receive_response():
                st.queue.put_nowait(("msg", msg))
        except Exception as e:
            st.queue.put_nowait(("exc", e))
        finally:
            st.queue.put_nowait(("end", _END))

    async def _drain(self, st: SessionState, ev: Callable[..., HollowEvent]):
        saw_result = False
        while True:
            kind, item = await st.queue.get()
            if kind == "event":
                yield item
            elif kind == "msg":
                for e in self.map_message(item, st, ev):
                    saw_result = saw_result or e.type == "done"
                    yield e
            elif kind == "exc":
                yield ev("error", message=f"{type(item).__name__}: {item}")
            else:
                break
        if st.halt_reasons is not None and not saw_result:
            yield ev("done", halted=True)
        elif not saw_result:
            yield ev("done", interrupted=True)

    def map_message(
        self, msg: Any, st: SessionState, ev: Callable[..., HollowEvent]
    ) -> list[HollowEvent]:
        out: list[HollowEvent] = []
        if isinstance(msg, AssistantMessage):
            if msg.parent_tool_use_id is None:
                for b in msg.content:
                    if isinstance(b, TextBlock) and b.text:
                        out.append(ev("text", text=b.text))
                    elif isinstance(b, ToolUseBlock):
                        out.append(ev("tool_use", id=b.id, name=b.name, input=dict(b.input)))
        elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
            for b in msg.content:
                if isinstance(b, ToolResultBlock):
                    out.append(
                        ev(
                            "tool_result",
                            tool_use_id=b.tool_use_id,
                            content=_flatten(b.content),
                            is_error=bool(b.is_error),
                        )
                    )
        elif isinstance(msg, ResultMessage):
            st.sdk_session_id = msg.session_id or st.sdk_session_id
            halted = st.halt_reasons is not None
            deferred = msg.deferred_tool_use
            if deferred is not None:
                out.append(
                    ev(
                        "text",
                        text=(
                            f"'{deferred.name}' is waiting for approval. The session continues "
                            "by itself when it is decided."
                        ),
                        system=True,
                    )
                )
            if msg.is_error and not halted and msg.subtype != "error_max_turns":
                out.append(ev("error", message=f"{msg.subtype}: {msg.result or ''}".strip()))
            out.append(
                ev(
                    "done",
                    halted=halted,
                    subtype=msg.subtype,
                    is_error=msg.is_error,
                    cost_usd=msg.total_cost_usd,
                    usage=msg.usage,
                    num_turns=msg.num_turns,
                    duration_ms=msg.duration_ms,
                    sdk_session_id=msg.session_id,
                    **(
                        {"deferred": True, "deferred_tool": deferred.name}
                        if deferred is not None
                        else {}
                    ),
                )
            )
        elif isinstance(msg, SystemMessage):
            pass
        return out


def _flatten(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in content)
    return "" if content is None else str(content)
