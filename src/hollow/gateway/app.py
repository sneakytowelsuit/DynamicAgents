"""The hollow MCP gateway: one ASGI app, `/mcp/<server>` per downstream server (+ `skills`).

Request flow (docs/phase3-gateway-identity.md):

  harness --MCP/HTTP, `Authorization: Bearer <capability token>`--> gateway
     tools/list  per-server catalog (downstream, cached) filtered by the session ledger
     tools/call  capability token -> live session -> ledger re-check -> CredentialBroker ->
                 downstream MCP call (Bearer <credential> + credential headers) -> AuditRecord

The transport is the official `mcp` SDK's stateless streamable HTTP (`json_response`): every
request is self-contained, so there is no server-to-client channel and `tools/list_changed`
cannot be sent. Instead each `tools/list` is recomputed on request, and the list is a superset
of what the ledger permits right now (see `Gateway._listed`); `tools/call` is the enforcement.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from fnmatch import fnmatchcase
from typing import Any

import mcp_types as types
from mcp.server.lowlevel.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from hollow.core import problems as P
from hollow.core import toolgate
from hollow.core.gates import GateEngine
from hollow.core.profile import ToolNaming
from hollow.core.runtime import decision_summary
from hollow.core.toolgate import args_digest
from hollow.core.types import (
    PROBLEM_MEDIA_TYPE,
    ApprovalState,
    AuditLog,
    AuditRecord,
    Credential,
    CredentialBroker,
    CredentialUnavailable,
    Decision,
    IdentityMode,
    McpServerSpec,
    Problem,
    ToolCall,
    Verdict,
)
from hollow.gateway import skilltools
from hollow.gateway.downstream import (
    Connector,
    ToolCatalog,
    http_connector,
    list_all,
)
from hollow.gateway.problems import (
    PROBLEM_DOWNSTREAM_ERROR,
    PROBLEM_SESSION_NOT_ACTIVE,
    PROBLEM_TOOL_NOT_PERMITTED,
    PROBLEM_UNKNOWN_TOOL,
    model_text,
    problem,
)
from hollow.gateway.sandbox import NoSandbox, ScriptSandbox
from hollow.gateway.session import SessionHandle, SessionProvider
from hollow.gateway.tokens import Capability, CapabilityTokens, TokenError

log = logging.getLogger(__name__)

SKILLS = skilltools.SERVER_NAME
_SCOPE_KEY = "hollow.gateway"

#: (session_id, server, tool, problem) -> None, called when a credential needs the user back.
WaitHook = Callable[[str, str, str, Problem], None]


class Gateway:
    def __init__(
        self,
        servers: Sequence[McpServerSpec],
        broker: CredentialBroker,
        sessions: SessionProvider,
        tokens: CapabilityTokens,
        *,
        naming: ToolNaming,
        audit: AuditLog | None = None,
        base_uri: str = P.DEFAULT_BASE_URI,
        connector: Connector = http_connector,
        catalog_ttl_s: float = 300.0,
        on_wait_for_user: WaitHook | None = None,
        engine: GateEngine | None = None,
        sandbox: ScriptSandbox | None = None,
    ):
        self.sandbox: ScriptSandbox = sandbox or NoSandbox()
        self.servers: dict[str, McpServerSpec] = {s.name: s for s in servers}
        if SKILLS in self.servers:
            raise ValueError(f"'{SKILLS}' is reserved for the built-in skill-tools server")
        self.naming = naming  # how the harness spells `<server>`/`<tool>` (adapter profile)
        self.broker = broker
        self.sessions = sessions
        self.tokens = tokens
        self.audit = audit
        self.base_uri = base_uri
        self.connector = connector
        self.catalog = ToolCatalog(ttl_s=catalog_ttl_s)
        self.on_wait_for_user = on_wait_for_user
        # TOOL-stage gates (docs/wave4.md section 3). None = no per-tool gating (tests, tools-only
        # embedders); the host always passes its engine.
        self.engine = engine
        self._server = Server(
            "hollow-gateway", on_list_tools=self._on_list_tools, on_call_tool=self._on_call_tool
        )
        self._manager = StreamableHTTPSessionManager(
            app=self._server,
            json_response=True,
            stateless=True,
            # The capability token is the control; Host-header checks would only break
            # container hostnames.
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        self._runner: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._start_lock = asyncio.Lock()

    # -- ASGI --------------------------------------------------------------------------

    async def asgi(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Mount at `/mcp` (paths `/mcp/<server>`) or anywhere: the LAST path segment names
        the server."""
        if scope["type"] == "lifespan":
            return
        if scope["type"] != "http":
            return
        name = scope["path"].rstrip("/").rsplit("/", 1)[-1]
        if name not in self.servers and name != SKILLS:
            await self._problem_response(
                404, problem("not-found", f"no MCP server named '{name}'", base_uri=self.base_uri)
            )(scope, receive, send)
            return
        auth = Request(scope).headers.get("authorization", "")
        scheme, _, token = auth.partition(" ")
        try:
            if scheme.lower() != "bearer" or not token.strip():
                raise TokenError("missing capability token")
            cap = self.tokens.verify(token.strip())
        except TokenError as e:
            resp = self._problem_response(
                401, P.unauthorized(str(e), base_uri=self.base_uri), {"WWW-Authenticate": "Bearer"}
            )
            await resp(scope, receive, send)
            return
        await self._ensure_running()
        scope[_SCOPE_KEY] = (name, cap)
        await self._manager.handle_request(scope, receive, send)

    @staticmethod
    def _problem_response(
        status: int, p: Problem, headers: Mapping[str, str] | None = None
    ) -> JSONResponse:
        return JSONResponse(
            p.to_dict(),
            status_code=status,
            media_type=PROBLEM_MEDIA_TYPE,
            headers=dict(headers or {}),
        )

    async def _ensure_running(self) -> None:
        # StreamableHTTPSessionManager.run() is an async context manager that must be entered
        # and exited by the same task and cannot be restarted: hold it in one background task,
        # started on first use (so mounting needs no lifespan plumbing).
        async with self._start_lock:
            if self._runner is None:
                self._runner = asyncio.create_task(self._run_manager())
            await self._ready.wait()

    async def _run_manager(self) -> None:
        async with self._manager.run():
            self._ready.set()
            await self._stop.wait()

    async def aclose(self) -> None:
        self._stop.set()
        if self._runner is not None:
            with contextlib.suppress(Exception):
                await self._runner
            self._runner = None

    # -- handlers ----------------------------------------------------------------------

    @staticmethod
    def _binding(ctx: Any) -> tuple[str, Capability]:
        req = getattr(ctx, "request", None)
        bound = req.scope.get(_SCOPE_KEY) if req is not None else None
        if bound is None:  # pragma: no cover  (the ASGI wrapper always sets it)
            raise MCPError(-32600, "request did not come through the hollow gateway")
        return bound  # type: ignore[no-any-return]

    async def _on_list_tools(self, ctx: Any, params: Any) -> types.ListToolsResult:
        name, cap = self._binding(ctx)
        handle = self.sessions.gateway_session(cap.session_id)
        if handle is None:
            raise MCPError(-32001, self._inactive(cap).detail or "session not active")
        if name == SKILLS:
            tools = [
                types.Tool(
                    name=t.name, description=t.description, input_schema=dict(t.input_schema)
                )
                for t in skilltools.discover(handle.skills_dir, list(handle.visible)).values()
            ]
        else:
            spec = self.servers[name]
            try:
                tools = await self.catalog.get(name, lambda: self._fetch_catalog(spec, handle))
            except Exception as e:
                log.warning("tools/list for '%s' failed (%s); listing nothing", name, _why(e))
                tools = []
        listed = [t for t in tools if self._listed(handle, self.naming.full(name, t.name))]
        return types.ListToolsResult(tools=listed)

    def _listed(self, handle: SessionHandle, full: str) -> bool:
        """tools/list filter. The harness lists once, when it connects (before any skill has
        loaded) and a stateless transport cannot push `list_changed`, so listing only what the
        ledger permits at that moment would hide a skill's tools for the whole session. So: a
        tool is listed if the ledger permits it now OR a visible (not hidden/denied) skill names
        it in its `allowed-tools`. Tools nothing references are never listed. The list is
        advisory; `tools/call` re-checks the ledger."""
        if handle.ledger.permits(full, {}):
            return True
        for m in handle.visible.values():
            for pat in m.allowed_tools:
                if fnmatchcase(full, pat.partition("(")[0].strip()):
                    return True
        return False

    async def _fetch_catalog(self, spec: McpServerSpec, handle: SessionHandle) -> list[types.Tool]:
        agent = dataclasses.replace(spec, identity=IdentityMode.AGENT, tool_identity={})
        cred = await self.broker.credential_for(
            server=agent, tool="tools/list", request=handle.request
        )
        async with self.connector(spec, cred) as client:
            return await list_all(client)

    async def _on_call_tool(
        self, ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        name, cap = self._binding(ctx)
        tool, args = params.name, dict(params.arguments or {})
        t0 = time.monotonic()
        handle = self.sessions.gateway_session(cap.session_id)
        if handle is None:
            prob = self._inactive(cap)
            await self._audit(None, cap, name, tool, args, "denied", prob, None, (), (), t0)
            return self._error(prob)
        full = self.naming.full(name, tool)
        skill = self._skill_for(handle, full)
        ids, approvers = await self._approvals(handle, skill)
        if not handle.ledger.permits(full, args):
            prob = problem(
                PROBLEM_TOOL_NOT_PERMITTED,
                f"Tool '{full}' is not permitted in this session.",
                base_uri=self.base_uri,
                session_id=handle.session_id,
                request_id=handle.request.request_id,
                tool=full,
            )
            self._emit(handle, "denied", skill, name, tool, prob)
            await self._audit(
                handle, cap, name, tool, args, "denied", prob, None, ids, approvers, t0
            )
            return self._error(prob)
        decision: Decision | None = None
        if self.engine is not None:
            decision, refused = await self._tool_gate(
                handle, cap, name, tool, full, args, skill, ids, approvers, t0
            )
            if refused is not None:
                return refused
        if name == SKILLS:
            return await self._call_skill(
                handle, cap, tool, args, skill, ids, approvers, t0, decision, full
            )
        spec = self.servers[name]
        req = dataclasses.replace(
            handle.request, extra={**handle.request.extra, "approval_ids": list(ids)}
        )
        try:
            cred = await self.broker.credential_for(server=spec, tool=tool, request=req)
        except CredentialUnavailable as e:
            return await self._credential_failed(
                handle, cap, spec, tool, args, skill, ids, approvers, t0, e
            )
        except Exception as e:
            log.exception("credential broker failed")
            prob = problem(
                P.PROBLEM_INTERNAL,
                f"credential broker error ({type(e).__name__})",
                base_uri=self.base_uri,
            )
            await self._audit(
                handle, cap, name, tool, args, "error", prob, None, ids, approvers, t0
            )
            return self._error(prob)
        # Consume a `call`-scope grant only now: the credential lookup above can fail without
        # side effects, and that must not burn the approval.
        refused = await self._consume(
            handle, cap, name, tool, full, args, skill, decision, ids, approvers, t0
        )
        if refused is not None:
            return refused
        if decision is not None:
            ids = tuple(sorted({*ids, *decision.consume}))
        try:
            async with self.connector(spec, cred) as client:
                result = await client.call_tool(tool, args or None)
        except Exception as e:
            prob = problem(
                PROBLEM_DOWNSTREAM_ERROR,
                f"'{name}' did not complete the call ({_why(e)}).",
                base_uri=self.base_uri,
                server=name,
                tool=tool,
            )
            self._emit(handle, "error", skill, name, tool, prob)
            await self._audit(
                handle, cap, name, tool, args, "error", prob, cred, ids, approvers, t0
            )
            return self._error(prob)
        if result.is_error:
            prob = problem(
                PROBLEM_DOWNSTREAM_ERROR,
                _first_text(result) or "the tool reported an error",
                base_uri=self.base_uri,
                server=name,
                tool=tool,
            )
            await self._audit(
                handle, cap, name, tool, args, "error", prob, cred, ids, approvers, t0
            )
        else:
            await self._audit(
                handle, cap, name, tool, args, "allowed", None, cred, ids, approvers, t0
            )
        return result

    async def _call_skill(
        self,
        handle: SessionHandle,
        cap: Capability,
        tool: str,
        args: dict[str, Any],
        skill: str | None,
        ids: tuple[str, ...],
        approvers: tuple[str, ...],
        t0: float,
        decision: Decision | None = None,
        full: str = "",
    ) -> types.CallToolResult:
        tools = skilltools.discover(handle.skills_dir, [skill] if skill else [])
        st = tools.get(tool)
        if st is None:
            prob = problem(
                PROBLEM_UNKNOWN_TOOL, f"no skill tool named '{tool}'", base_uri=self.base_uri
            )
            await self._audit(
                handle, cap, SKILLS, tool, args, "denied", prob, None, ids, approvers, t0
            )
            return self._error(prob)
        bad = skilltools.validate_args(st, args)
        if bad:
            prob = problem(
                P.PROBLEM_VALIDATION,
                f"invalid arguments for '{tool}': {bad}",
                base_uri=self.base_uri,
            )
            await self._audit(
                handle, cap, SKILLS, tool, args, "error", prob, None, ids, approvers, t0
            )
            return self._error(prob)
        refused = await self._consume(
            handle, cap, SKILLS, tool, full, args, skill, decision, ids, approvers, t0
        )
        if refused is not None:
            return refused
        if decision is not None:
            ids = tuple(sorted({*ids, *decision.consume}))
        run = await skilltools.run(st, args, handle.workspace, self.sandbox)
        if run.ok:
            await self._audit(
                handle, cap, SKILLS, tool, args, "allowed", None, None, ids, approvers, t0
            )
            return types.CallToolResult(content=[types.TextContent(text=run.output)])
        why = run.output if run.timed_out else f"exit code {run.exit_code}: {run.output[:500]}"
        prob = problem(
            PROBLEM_DOWNSTREAM_ERROR, f"skill tool '{tool}' failed ({why})", base_uri=self.base_uri
        )
        await self._audit(handle, cap, SKILLS, tool, args, "error", prob, None, ids, approvers, t0)
        return self._error(prob)

    async def _credential_failed(
        self,
        handle: SessionHandle,
        cap: Capability,
        spec: McpServerSpec,
        tool: str,
        args: dict[str, Any],
        skill: str | None,
        ids: tuple[str, ...],
        approvers: tuple[str, ...],
        t0: float,
        e: CredentialUnavailable,
    ) -> types.CallToolResult:
        prob = e.problem
        self._emit(
            handle, "credential", skill, spec.name, tool, prob, wait_for_user=e.wait_for_user
        )
        if e.wait_for_user and self.on_wait_for_user is not None:
            try:
                self.on_wait_for_user(handle.session_id, spec.name, tool, prob)
            except Exception:
                log.exception("wait_for_user hook failed")
        await self._audit(
            handle, cap, spec.name, tool, args, "denied", prob, None, ids, approvers, t0, spec=spec
        )
        return self._error(prob, waiting=e.wait_for_user)

    # -- TOOL stage -----------------------------------------------------------------------

    async def _tool_gate(
        self,
        handle: SessionHandle,
        cap: Capability,
        name: str,
        tool: str,
        full: str,
        args: dict[str, Any],
        skill: str | None,
        ids: tuple[str, ...],
        approvers: tuple[str, ...],
        t0: float,
    ) -> tuple[Decision | None, types.CallToolResult | None]:
        """Evaluate the TOOL-stage gates (operator tool_gates union the loaded skill's
        `hollow-tool-requires`). (decision, None) to go on; (None, error result) when refused.
        Nothing is consumed here, see `_consume`."""
        assert self.engine is not None
        call = ToolCall(full, args, args_digest(args), name, tool)
        manifest = toolgate.skill_for_tool(handle.ledger, handle.visible, full)
        skill = manifest.name if manifest else skill
        try:
            d = await self.engine.evaluate_tool(handle.request, manifest, call)
        except Exception:  # fail closed
            log.exception("tool gate evaluation failed for %s", full)
            prob = problem(
                P.PROBLEM_INTERNAL,
                "tool gate evaluation failed (blocked: fail closed)",
                base_uri=self.base_uri,
                tool=full,
            )
            await self._audit(
                handle, cap, name, tool, args, "denied", prob, None, ids, approvers, t0
            )
            return None, self._error(prob)
        if d.allowed:
            return d, None
        return None, await self._tool_refused(
            handle, cap, name, tool, full, args, skill, d, call, ids, approvers, t0
        )

    async def _consume(
        self,
        handle: SessionHandle,
        cap: Capability,
        name: str,
        tool: str,
        full: str,
        args: dict[str, Any],
        skill: str | None,
        decision: Decision | None,
        ids: tuple[str, ...],
        approvers: tuple[str, ...],
        t0: float,
    ) -> types.CallToolResult | None:
        """Use up the call-scope grants right before the downstream call. None = go ahead."""
        if decision is None or not decision.consume or self.engine is None:
            return None
        call = ToolCall(full, args, args_digest(args), name, tool)
        denied = await self.engine.consume(decision, handle.request, call)
        if denied is None:
            return None
        return await self._tool_refused(
            handle, cap, name, tool, full, args, skill, denied, call, ids, approvers, t0
        )

    async def _tool_refused(
        self,
        handle: SessionHandle,
        cap: Capability,
        name: str,
        tool: str,
        full: str,
        args: dict[str, Any],
        skill: str | None,
        d: Decision,
        call: ToolCall,
        ids: tuple[str, ...],
        approvers: tuple[str, ...],
        t0: float,
    ) -> types.CallToolResult:
        """Event + audit + model text for a denied or pending tool call (audited as "pending"
        when the call waits on an approval, "denied" otherwise)."""
        text, prob = toolgate.refusal(full, d)
        try:
            handle.emit("gate", **decision_summary(d), server=name, tool=full, kind="tool")
            if d.verdict is Verdict.PENDING:
                for data in toolgate.approval_events(d, call):
                    handle.emit("approval_requested", **data)
        except Exception:
            log.exception("could not emit tool gate events")
        outcome = "pending" if d.verdict is Verdict.PENDING else "denied"
        await self._audit(handle, cap, name, tool, args, outcome, prob, None, ids, approvers, t0)
        return types.CallToolResult(content=[types.TextContent(text=text)], is_error=True)

    # -- helpers -----------------------------------------------------------------------

    def _inactive(self, cap: Capability) -> Problem:
        return problem(
            PROBLEM_SESSION_NOT_ACTIVE,
            f"Session {cap.session_id} has no running turn on this runtime (cold or finished); "
            "MCP tools are only available during a live turn.",
            base_uri=self.base_uri,
            session_id=cap.session_id,
        )

    @staticmethod
    def _error(prob: Problem, *, waiting: bool = False) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(text=model_text(prob, waiting=waiting))], is_error=True
        )

    @staticmethod
    def _skill_for(handle: SessionHandle, full: str) -> str | None:
        for skill, patterns in handle.ledger.unlocked_by().items():
            if any(fnmatchcase(full, p.partition("(")[0].strip()) for p in patterns):
                return skill
        return None

    async def _approvals(
        self, handle: SessionHandle, skill: str | None
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        store = handle.request.approvals
        if store is None or skill is None:
            return (), ()
        now = time.time()
        try:
            rows = await store.list_for_session(handle.session_id)
        except Exception:
            log.exception("approvals lookup failed")
            return (), ()
        live = [
            a
            for a in rows
            if a.skill == skill
            and a.state is ApprovalState.GRANTED
            and (a.expires_at is None or a.expires_at > now)
            and (a.effective_at is None or a.effective_at <= now)
        ]
        ids = tuple(sorted(a.id for a in live))
        who = tuple(sorted({a.decided_by for a in live if a.decided_by}))
        return ids, who

    def _emit(
        self,
        handle: SessionHandle,
        kind: str,
        skill: str | None,
        server: str,
        tool: str,
        prob: Problem,
        *,
        wait_for_user: bool = False,
    ) -> None:
        """A `gate`-shaped event (same keys as `decision_summary`) so the UI shows the problem."""
        try:
            handle.emit(
                "gate",
                stage="tool",
                skill=skill,
                verdict="deny",
                halt=False,
                reasons=[prob.detail or prob.title or kind],
                outcomes=[],
                problem=prob.to_dict(),
                server=server,
                tool=tool,
                kind=kind,
                wait_for_user=wait_for_user,
            )
        except Exception:
            log.exception("could not emit gateway event")

    async def _audit(
        self,
        handle: SessionHandle | None,
        cap: Capability,
        server: str,
        tool: str,
        args: Mapping[str, Any],
        outcome: str,
        prob: Problem | None,
        cred: Credential | None,
        ids: Sequence[str],
        approvers: Sequence[str],
        t0: float,
        *,
        spec: McpServerSpec | None = None,
    ) -> None:
        if self.audit is None:
            return
        spec = spec or self.servers.get(server)
        mode: IdentityMode | None = cred.mode if cred else None
        if mode is None and spec is not None:
            mode = spec.identity_for(tool)
        full = self.naming.full(server, tool)
        skill = self._skill_for(handle, full) if handle else None
        rec = AuditRecord(
            id=uuid.uuid4().hex,
            ts=time.time(),
            session_id=cap.session_id,
            request_id=handle.request.request_id if handle else cap.request_id,
            server=server,
            tool=tool,
            skill=skill,
            requester=handle.request.principal.subject if handle else "unknown",
            acting_as=cred.subject if cred else None,
            actor=cred.actor if cred else None,
            identity_mode=mode if server != SKILLS else None,
            approval_ids=tuple(ids),
            approvers=tuple(approvers),
            token_jti=cred.jti if cred else None,
            outcome=outcome,  # type: ignore[arg-type]
            problem=prob.to_dict() if prob else None,
            args_digest=args_digest(args),
            duration_ms=(time.monotonic() - t0) * 1000,
        )
        try:
            await self.audit.append(rec)
        except Exception:
            log.exception("audit write failed for %s/%s", server, tool)


def _first_text(result: types.CallToolResult) -> str:
    for c in result.content:
        t = getattr(c, "text", None)
        if t:
            return str(t)[:500]
    return ""


def _why(e: BaseException) -> str:
    if isinstance(e, BaseExceptionGroup) and e.exceptions:
        return _why(e.exceptions[0])
    return f"{type(e).__name__}: {str(e)[:200]}"
