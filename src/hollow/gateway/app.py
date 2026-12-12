"""The hollow MCP gateway: one ASGI app, `/mcp/<server>` per downstream server (+ `skills`).

Spec posture (docs/mcp-compliance.md): sessionless MCP (SEP-2567), tasks (SEP-2663), out-of-band
approval (SEP-2848), actionable denials (SEP-2643).

  harness --MCP/HTTP, `Authorization: Bearer <capability token>`--> gateway
     tools/list  every tool the session owner could ever use (identity + config, never ledger
                 state) plus `load_skill`; downstream catalogs are cached
     tools/call  token -> session (stores) -> ledger check -> TOOL gates -> CredentialBroker ->
                 downstream MCP call (Bearer <credential> + credential headers) -> AuditRecord

The gateway holds no per-connection state. The capability token names the hollow session and its
owner; the ledger, approvals, tasks and skills all come from the stores, so a cold session works
and the gateway can run in its own process. A call to a tool whose skill is not loaded is refused
with an error that tells the model what to do first ("Load skill X first (load_skill)"), the
SEP-2567 recommended pattern, plus the SEP-2643 envelope for clients that read it.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from fnmatch import fnmatchcase
from typing import Any

import mcp_types as types
from mcp.server.lowlevel.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp_types import CLIENT_CAPABILITIES_META_KEY
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from hollow.core import problems as P
from hollow.core import toolgate
from hollow.core.gates import GateEngine
from hollow.core.jcs import has_duplicate_keys
from hollow.core.loading import LoadResult, load_skill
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
    LedgerStore,
    McpServerSpec,
    McpTask,
    Problem,
    SkillSource,
    TaskStore,
    Verdict,
)
from hollow.gateway import denials, skilltools
from hollow.gateway.calls import Call, Outcome
from hollow.gateway.denials import TASKS_EXT
from hollow.gateway.downstream import (
    Connector,
    ToolCatalog,
    http_connector,
    list_all,
)
from hollow.gateway.problems import (
    PROBLEM_DOWNSTREAM_ERROR,
    PROBLEM_SKILL_NOT_LOADED,
    PROBLEM_TOOL_NOT_PERMITTED,
    PROBLEM_UNKNOWN_TOOL,
    model_text,
    problem,
)
from hollow.gateway.sandbox import NoSandbox, ScriptSandbox
from hollow.gateway.session import SessionHandle, SessionRefused, SessionResolver
from hollow.gateway.tasks import TaskService
from hollow.gateway.tokens import Capability, CapabilityTokens, TokenError
from hollow.policy.history import HistoryRecorder, has_dogwood_gate

log = logging.getLogger(__name__)

SKILLS = skilltools.SERVER_NAME
LOAD_SKILL = "load_skill"
_SCOPE_KEY = "hollow.gateway"
_DUP_KEY = "hollow.duplicate_args"
MAX_BODY = 4 * 1024 * 1024

#: (session_id, server, tool, problem) -> None, called when a credential needs the user back.
WaitHook = Callable[[str, str, str, Problem], None]

#: a tool result, or (for a task-capable client with a pending approval) a CreateTaskResult dict
CallResult = types.CallToolResult | dict[str, Any]


class TaskParams(types.RequestParams):
    """Params of tasks/get, tasks/update, tasks/cancel (SEP-2663)."""

    task_id: str = Field(alias="taskId")
    input_responses: dict[str, Any] | None = Field(default=None, alias="inputResponses")


class Gateway:
    def __init__(
        self,
        servers: Sequence[McpServerSpec],
        broker: CredentialBroker,
        resolver: SessionResolver,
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
        sources: SkillSource | None = None,
        ledgers: LedgerStore | None = None,
        task_store: TaskStore | None = None,
        task_ttl_s: float = 7 * 24 * 3600.0,
        task_poll_s: float = 5.0,
        task_exec_deadline_s: float = 600.0,
        history: HistoryRecorder | None = None,
    ):
        self.sandbox: ScriptSandbox = sandbox or NoSandbox()
        self.servers: dict[str, McpServerSpec] = {s.name: s for s in servers}
        if SKILLS in self.servers:
            raise ValueError(f"'{SKILLS}' is reserved for the built-in skill-tools server")
        self.naming = naming  # how the harness spells `<server>`/`<tool>` (adapter profile)
        self.broker = broker
        self.resolver = resolver
        self.tokens = tokens
        self.audit = audit
        self.base_uri = base_uri
        self.connector = connector
        self.catalog = ToolCatalog(ttl_s=catalog_ttl_s)
        self.on_wait_for_user = on_wait_for_user
        # TOOL-stage gates (docs/wave4.md section 3). None = no per-tool gating (tests, tools-only
        # embedders); the host always passes its engine.
        self.engine = engine
        # Event history for Dogwood gates (docs/policy-dogwood.md); None = not recorded.
        self.history = history
        self.sources = sources  # `load_skill` reads SKILL.md and the file list from here
        self.ledgers = ledgers  # `load_skill` records its unlock here
        self.tasks = TaskService(
            self,
            task_store,
            ttl_s=task_ttl_s,
            poll_s=task_poll_s,
            exec_deadline_s=task_exec_deadline_s,
        )
        self._server = Server(
            "hollow-gateway", on_list_tools=self._on_list_tools, on_call_tool=self._on_call_tool
        )
        # Extensions this server speaks (advertised in server/discover).
        self._server.extensions[denials.ACTIONABLE_DENIALS_EXT] = {}
        if task_store is not None:
            self._server.extensions[TASKS_EXT] = {}
            self._server.add_request_handler("tasks/get", TaskParams, self._tasks_get)
            self._server.add_request_handler("tasks/update", TaskParams, self._tasks_update)
            self._server.add_request_handler("tasks/cancel", TaskParams, self._tasks_cancel)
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
        receive, refused = await self._check_duplicates(scope, receive)
        if refused is not None:
            await refused(scope, receive, send)
            return
        await self._manager.handle_request(scope, receive, send)

    async def _check_duplicates(
        self, scope: Scope, receive: Receive
    ) -> tuple[Receive, JSONResponse | None]:
        """SEP-2848 call binding: a JSON object with duplicate member names is ambiguous (a
        parser keeps one of them, an approver may have seen the other). The body is parsed here,
        where it first enters a trusted parser: a `tools/call` with duplicate names is flagged
        (the handler answers `isError`); duplicates in any other request are `-32600`."""
        if scope["method"] != "POST":
            return receive, None
        chunks: list[bytes] = []
        size = 0
        while True:
            msg = await receive()
            if msg["type"] != "http.request":  # disconnect before a full body
                return receive, None
            chunks.append(msg.get("body", b""))
            size += len(chunks[-1])
            if size > MAX_BODY:
                return receive, self._problem_response(
                    413, problem("bad-request", "request body too large", base_uri=self.base_uri)
                )
            if not msg.get("more_body"):
                break
        body = b"".join(chunks)
        if has_duplicate_keys(body):
            method = None
            with contextlib.suppress(ValueError):
                loaded = json.loads(body)
                method = loaded.get("method") if isinstance(loaded, dict) else None
            if method == "tools/call":
                scope[_DUP_KEY] = True
            else:
                rid = None
                with contextlib.suppress(ValueError):
                    rid = json.loads(body).get("id")
                return receive, JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {
                            "code": -32600,
                            "message": "Invalid Request: duplicate member names",
                        },
                    },
                    status_code=400,
                )
        sent = False

        async def replay() -> Any:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return replay, None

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
        await self.tasks.aclose()
        self._stop.set()
        if self._runner is not None:
            with contextlib.suppress(Exception):
                await self._runner
            self._runner = None

    # -- request plumbing --------------------------------------------------------------

    @staticmethod
    def _binding(ctx: Any) -> tuple[str, Capability]:
        req = getattr(ctx, "request", None)
        bound = req.scope.get(_SCOPE_KEY) if req is not None else None
        if bound is None:  # pragma: no cover  (the ASGI wrapper always sets it)
            raise MCPError(-32600, "request did not come through the hollow gateway")
        return bound  # type: ignore[no-any-return]

    @staticmethod
    def client_supports_tasks(ctx: Any) -> bool:
        """Did THIS request declare the tasks extension (SEP-2663: per-request capabilities,
        2026-07-28 and later only; a server MUST NOT return a task to a client that did not)?"""
        if getattr(ctx, "protocol_version", None) not in MODERN_PROTOCOL_VERSIONS:
            return False
        meta = (getattr(ctx, "params", None) or {}).get("_meta") or {}
        caps = meta.get(CLIENT_CAPABILITIES_META_KEY) or {}
        return TASKS_EXT in (caps.get("extensions") or {})

    async def resolve(self, cap: Capability) -> SessionHandle:
        return await self.resolver.resolve(cap)

    # -- tools/list --------------------------------------------------------------------

    async def _on_list_tools(self, ctx: Any, params: Any) -> types.ListToolsResult:
        """Unconditional per SEP-2567: the list depends on the authorization presented (the
        token's session owner: which skills they may see) and on configuration, never on the
        ledger or anything another request did. 2025-11-25 clients get the same list (the old
        gateway filtered by a warm session but could not send `list_changed` either)."""
        name, cap = self._binding(ctx)
        try:
            handle = await self.resolve(cap)
        except SessionRefused as e:
            raise MCPError(-32001, e.problem.detail or "session not found") from None
        if name == SKILLS:
            refs = [
                m.name
                for m in handle.visible.values()
                if any(
                    fnmatchcase(p.partition("(")[0].strip(), self.naming.tool_glob(SKILLS))
                    for p in m.allowed_tools
                )
            ]
            if handle.ensure_files is not None and refs:
                await handle.ensure_files(refs)
            tools = [
                types.Tool(
                    name=t.name, description=t.description, input_schema=dict(t.input_schema)
                )
                for t in skilltools.discover(handle.skills_dir, refs).values()
            ]
            listed = [t for t in tools if self._listed(handle, self.naming.full(name, t.name))]
            listed.append(_load_skill_tool())
            return types.ListToolsResult(tools=listed)
        spec = self.servers[name]
        try:
            tools = await self.catalog.get(name, lambda: self._fetch_catalog(spec, handle))
        except Exception as e:
            log.warning("tools/list for '%s' failed (%s); listing nothing", name, _why(e))
            tools = []
        listed = [t for t in tools if self._listed(handle, self.naming.full(name, t.name))]
        return types.ListToolsResult(tools=listed)

    def _listed(self, handle: SessionHandle, full: str) -> bool:
        """Could this session owner ever use `full`? True when it is a base tool or a skill the
        owner may see (policy) names it in `allowed-tools`. Tools nothing references are never
        listed. Ledger state plays no part: whether the skill is loaded is checked at call time."""
        if any(fnmatchcase(full, b) for b in handle.ledger.base_tools()):
            return True
        return bool(self._unlockers(handle, full))

    @staticmethod
    def _unlockers(handle: SessionHandle, full: str) -> list[str]:
        out = []
        for m in handle.visible.values():
            if any(fnmatchcase(full, p.partition("(")[0].strip()) for p in m.allowed_tools):
                out.append(m.name)
        return out

    async def _fetch_catalog(self, spec: McpServerSpec, handle: SessionHandle) -> list[types.Tool]:
        agent = dataclasses.replace(spec, identity=IdentityMode.AGENT, tool_identity={})
        cred = await self.broker.credential_for(
            server=agent, tool="tools/list", request=handle.request
        )
        async with self.connector(spec, cred) as client:
            return await list_all(client)

    # -- tools/call --------------------------------------------------------------------

    async def _on_call_tool(self, ctx: Any, params: types.CallToolRequestParams) -> CallResult:
        name, cap = self._binding(ctx)
        tool, args = params.name, dict(params.arguments or {})
        t0 = time.monotonic()
        try:
            handle = await self.resolve(cap)
        except SessionRefused as e:
            await self._audit(None, cap, name, tool, args, "denied", e.problem, None, (), (), t0)
            return self._error(e.problem, remediation="unavailable")
        full = self.naming.full(name, tool)
        skill = self._skill_for(handle, full)
        ids, approvers = await self._approvals(handle, skill)
        c = Call(
            handle, cap, name, tool, full, args, skill, ids, approvers, t0,
            tasks=self.client_supports_tasks(ctx) and self.tasks.enabled,
        )  # fmt: skip
        if ctx.request.scope.get(_DUP_KEY):
            prob = problem(
                P.PROBLEM_VALIDATION,
                "The arguments contain duplicate member names, so they are ambiguous.",
                base_uri=self.base_uri,
            )
            await self._audit(
                handle, cap, name, tool, args, "error", prob, None, ids, approvers, t0
            )
            return self._error(prob, remediation=None)
        if name == SKILLS and tool == LOAD_SKILL:
            return await self._call_load_skill(c)
        if not handle.ledger.permits(full, args):
            return await self._not_permitted(c)
        decision: Decision | None = None
        if self.engine is not None:
            decision, refused = await self._tool_gate(c)
            if refused is not None:
                return refused
        return (await self._run_call(c, decision)).result

    async def _not_permitted(self, c: Call) -> types.CallToolResult:
        """The ledger does not permit the call. When a skill the owner may see would unlock the
        tool and is not loaded yet, tell the model to load it (SEP-2567's recommended pattern);
        otherwise the call can never work for this principal."""
        h = c.handle
        unlockers = [u for u in self._unlockers(h, c.full) if u not in h.loaded]
        if unlockers:
            names = " or ".join(f"'{u}'" for u in unlockers)
            prob = problem(
                PROBLEM_SKILL_NOT_LOADED,
                f"Load skill {names} first (load_skill) to use '{c.full}'",
                base_uri=self.base_uri,
                session_id=h.session_id,
                request_id=h.request.request_id,
                tool=c.full,
                skills=unlockers,
                next_steps=[
                    f"Call the load_skill tool with skill={unlockers[0]!r}, then call "
                    f"'{c.full}' again."
                ],
            )
            remediation: denials.Remediation = "available"
            hints = [denials.hint_load_skill(u) for u in unlockers]
        else:
            prob = problem(
                PROBLEM_TOOL_NOT_PERMITTED,
                f"Tool '{c.full}' is not permitted in this session.",
                base_uri=self.base_uri,
                session_id=h.session_id,
                request_id=h.request.request_id,
                tool=c.full,
            )
            remediation, hints = "unavailable", []
        self._emit(h, "denied", c.skill, c.server, c.tool, prob)
        await self._audit(
            h, c.cap, c.server, c.tool, c.args, "denied", prob, None, c.ids, c.approvers, c.t0
        )
        return self._error(prob, remediation=remediation, hints=hints)

    # -- load_skill --------------------------------------------------------------------

    async def _call_load_skill(self, c: Call) -> CallResult:
        h, name = c.handle, c.args.get("skill")
        if not isinstance(name, str) or not name:
            prob = problem(
                P.PROBLEM_VALIDATION,
                "load_skill needs a 'skill' argument (the skill name).",
                base_uri=self.base_uri,
            )
            await self._audit(
                h, c.cap, SKILLS, LOAD_SKILL, c.args, "error", prob, None, c.ids, c.approvers, c.t0
            )
            return self._error(prob, remediation=None)
        manifest = h.visible.get(name)
        if manifest is None or self.engine is None:
            prob = problem(
                P.PROBLEM_SKILL_UNAVAILABLE,
                f"Skill '{name}' is not available in this session.",
                base_uri=self.base_uri,
                skill=name,
            )
            await self._audit(
                h, c.cap, SKILLS, LOAD_SKILL, c.args, "denied", prob, None, c.ids, c.approvers, c.t0
            )
            return self._error(prob, remediation="unavailable")
        res = await self.do_load(h, manifest)
        outcome = "allowed" if res.allowed else "pending" if res.pending else "denied"
        prob = res.problem
        await self._audit(
            h, c.cap, SKILLS, LOAD_SKILL, c.args, outcome, prob, None, c.ids, c.approvers, c.t0
        )
        if res.allowed:
            return await self.load_result(h, manifest)
        text = res.model_text or "the skill could not be loaded"
        if res.pending and c.tasks:
            aids = tuple(
                sorted(
                    {
                        o.result.approval_id
                        for o in res.decision.outcomes
                        if o.result.verdict is Verdict.PENDING and o.result.approval_id
                    }
                )
            )
            if aids:
                return await self.tasks.create(
                    c, kind="load", name=manifest.name, approval_ids=aids, text=text
                )
        return self._result_error(
            text,
            denials.envelope("undisclosed" if res.pending else "unavailable"),
        )

    async def do_load(self, h: SessionHandle, manifest: Any) -> LoadResult:
        """LOAD gates + unlock + durable record, through the same core function the Claude
        `Skill` hook calls. Events go on the session's stream."""
        assert self.engine is not None
        res = await load_skill(
            self.engine,
            h.request,
            manifest,
            h.ledger,
            self.ledgers,
            loaded=manifest.name in h.loaded,
        )
        for type_, data in res.events:
            try:
                h.emit(type_, **data, via="gateway")
            except Exception:
                log.exception("could not emit %s", type_)
        if res.allowed:
            h.loaded.add(manifest.name)
            if self.history is not None:
                await self.history.record_skill_load(h.request, manifest.name)
        return res

    async def load_result(self, h: SessionHandle, manifest: Any) -> types.CallToolResult:
        """SKILL.md and the file list, like loading a skill through SEP-2640."""
        if self.sources is None:
            prob = problem(
                P.PROBLEM_INTERNAL, "no skill source is configured", base_uri=self.base_uri
            )
            return self._error(prob, remediation=None)
        try:
            bundle = await self.sources.fetch(manifest.name)
        except Exception as e:
            log.exception("could not fetch skill %s", manifest.name)
            prob = problem(
                P.PROBLEM_INTERNAL,
                f"could not read skill '{manifest.name}' ({type(e).__name__})",
                base_uri=self.base_uri,
            )
            return self._error(prob, remediation=None)
        body = bundle.files.get("SKILL.md", b"").decode("utf-8", "replace")
        files = [{"path": p, "size": len(d)} for p, d in sorted(bundle.files.items())]
        listing = "\n".join(f"- {f['path']} ({f['size']} bytes)" for f in files)
        return types.CallToolResult(
            content=[
                types.TextContent(text=body),
                types.TextContent(text=f"Skill '{manifest.name}' is loaded. Its files:\n{listing}"),
            ],
            structured_content={
                "skill": manifest.name,
                "files": files,
                "unlockedTools": list(manifest.allowed_tools),
            },
        )

    # -- the call itself ---------------------------------------------------------------

    async def _run_call(
        self,
        c: Call,
        decision: Decision | None,
        claim: Callable[[], Awaitable[bool]] | None = None,
    ) -> Outcome:
        """Everything after the gates: credential -> (claim) -> consume the call-scope grant ->
        run -> audit. `claim` is the task path's execution claim, taken after the credential
        lookup (which can fail without side effects) and before the grant is used up."""
        if c.server == SKILLS:
            return await self._run_skill_tool(c, decision, claim)
        h, spec = c.handle, self.servers[c.server]
        req = dataclasses.replace(h.request, extra={**h.request.extra, "approval_ids": list(c.ids)})
        try:
            cred = await self.broker.credential_for(server=spec, tool=c.tool, request=req)
        except CredentialUnavailable as e:
            res = await self._credential_failed(c, spec, e)
            return Outcome(res, "no", waiting=e.wait_for_user)
        except Exception as e:
            log.exception("credential broker failed")
            prob = problem(
                P.PROBLEM_INTERNAL,
                f"credential broker error ({type(e).__name__})",
                base_uri=self.base_uri,
            )
            await self._audit(
                h, c.cap, c.server, c.tool, c.args, "error", prob, None, c.ids, c.approvers, c.t0
            )
            return Outcome(self._error(prob, remediation=None), "no")
        claimed = False
        if claim is not None:
            if not await claim():
                return Outcome(self._error_text("claimed elsewhere"), "no", lost_claim=True)
            claimed = True
        # Consume a `call`-scope grant only now: the credential lookup above can fail without
        # side effects, and that must not burn the approval.
        refused = await self._consume(c, decision)
        if refused is not None:
            return Outcome(refused, "no", claimed=claimed, denied=True)
        ids = c.ids
        if decision is not None:
            ids = tuple(sorted({*ids, *decision.consume}))
        await self._history_request(c, decision)
        try:
            async with self.connector(spec, cred) as client:
                result = await client.call_tool(c.tool, c.args or None)
        except Exception as e:
            await self._history_result(c, ok=False)
            prob = problem(
                PROBLEM_DOWNSTREAM_ERROR,
                f"'{c.server}' did not complete the call ({_why(e)}).",
                base_uri=self.base_uri,
                server=c.server,
                tool=c.tool,
            )
            self._emit(h, "error", c.skill, c.server, c.tool, prob)
            await self._audit(
                h, c.cap, c.server, c.tool, c.args, "error", prob, cred, ids, c.approvers, c.t0
            )
            return Outcome(self._error(prob, remediation=None), "unknown", claimed=claimed)
        if result.is_error:
            prob = problem(
                PROBLEM_DOWNSTREAM_ERROR,
                _first_text(result) or "the tool reported an error",
                base_uri=self.base_uri,
                server=c.server,
                tool=c.tool,
            )
            await self._audit(
                h, c.cap, c.server, c.tool, c.args, "error", prob, cred, ids, c.approvers, c.t0
            )
        else:
            await self._audit(
                h, c.cap, c.server, c.tool, c.args, "allowed", None, cred, ids, c.approvers, c.t0
            )
        await self._history_result(c, ok=not result.is_error)
        return Outcome(result, "yes", claimed=claimed)

    async def _run_skill_tool(
        self,
        c: Call,
        decision: Decision | None,
        claim: Callable[[], Awaitable[bool]] | None,
    ) -> Outcome:
        h = c.handle
        if h.ensure_files is not None and c.skill:
            await h.ensure_files([c.skill])
        tools = skilltools.discover(h.skills_dir, [c.skill] if c.skill else [])
        st = tools.get(c.tool)
        if st is None:
            prob = problem(
                PROBLEM_UNKNOWN_TOOL, f"no skill tool named '{c.tool}'", base_uri=self.base_uri
            )
            await self._audit(
                h, c.cap, SKILLS, c.tool, c.args, "denied", prob, None, c.ids, c.approvers, c.t0
            )
            return Outcome(self._error(prob, remediation="unavailable"), "no")
        bad = skilltools.validate_args(st, c.args)
        if bad:
            prob = problem(
                P.PROBLEM_VALIDATION,
                f"invalid arguments for '{c.tool}': {bad}",
                base_uri=self.base_uri,
            )
            await self._audit(
                h, c.cap, SKILLS, c.tool, c.args, "error", prob, None, c.ids, c.approvers, c.t0
            )
            return Outcome(self._error(prob, remediation=None), "no")
        claimed = False
        if claim is not None:
            if not await claim():
                return Outcome(self._error_text("claimed elsewhere"), "no", lost_claim=True)
            claimed = True
        refused = await self._consume(c, decision)
        if refused is not None:
            return Outcome(refused, "no", claimed=claimed, denied=True)
        ids = c.ids
        if decision is not None:
            ids = tuple(sorted({*ids, *decision.consume}))
        await self._history_request(c, decision)
        run = await skilltools.run(st, c.args, h.workspace, self.sandbox)
        await self._history_result(c, ok=run.ok)
        if run.ok:
            await self._audit(
                h, c.cap, SKILLS, c.tool, c.args, "allowed", None, None, ids, c.approvers, c.t0
            )
            return Outcome(
                types.CallToolResult(content=[types.TextContent(text=run.output)]),
                "yes",
                claimed=claimed,
            )
        why = run.output if run.timed_out else f"exit code {run.exit_code}: {run.output[:500]}"
        prob = problem(
            PROBLEM_DOWNSTREAM_ERROR,
            f"skill tool '{c.tool}' failed ({why})",
            base_uri=self.base_uri,
        )
        await self._audit(
            h, c.cap, SKILLS, c.tool, c.args, "error", prob, None, ids, c.approvers, c.t0
        )
        return Outcome(self._error(prob, remediation=None), "yes", claimed=claimed)

    async def _history_request(self, c: Call, decision: Decision | None) -> None:
        """The call is about to run: write its `request` row unless a Dogwood gate judged it (that
        gate wrote the row, with its verdict, in the same locked section as the decision)."""
        if self.history is None:
            return
        if (
            decision is not None
            and self.engine is not None
            and has_dogwood_gate(self.engine.registry, decision.outcomes)
        ):
            return
        await self.history.record_request(c.handle.request, c.tool_call)

    async def _history_result(self, c: Call, *, ok: bool) -> None:
        if self.history is not None:
            await self.history.record_result(c.handle.request, c.tool_call, ok=ok)

    async def _credential_failed(
        self, c: Call, spec: McpServerSpec, e: CredentialUnavailable
    ) -> types.CallToolResult:
        prob = e.problem
        self._emit(
            c.handle, "credential", c.skill, spec.name, c.tool, prob, wait_for_user=e.wait_for_user
        )
        if e.wait_for_user and self.on_wait_for_user is not None:
            try:
                self.on_wait_for_user(c.handle.session_id, spec.name, c.tool, prob)
            except Exception:
                log.exception("wait_for_user hook failed")
        await self._audit(
            c.handle, c.cap, spec.name, c.tool, c.args, "denied", prob, None, c.ids, c.approvers,
            c.t0, spec=spec,
        )  # fmt: skip
        return self._error(prob, waiting=e.wait_for_user, remediation="undisclosed")

    # -- TOOL stage -----------------------------------------------------------------------

    async def evaluate_gate(self, c: Call) -> tuple[Decision, str | None]:
        """TOOL-stage gates (operator tool_gates union the loaded skill's `hollow-tool-requires`)
        for `c`. Returns the decision and the skill name whose rules applied. Raises on an
        evaluation failure (callers fail closed)."""
        assert self.engine is not None
        manifest = toolgate.skill_for_tool(c.handle.ledger, c.handle.visible, c.full)
        skill = manifest.name if manifest else c.skill
        d = await self.engine.evaluate_tool(c.handle.request, manifest, c.tool_call)
        return d, skill

    async def _tool_gate(self, c: Call) -> tuple[Decision | None, CallResult | None]:
        """(decision, None) to go on; (None, refusal) when refused. Nothing is consumed here,
        see `_consume`."""
        try:
            d, skill = await self.evaluate_gate(c)
        except Exception:  # fail closed
            log.exception("tool gate evaluation failed for %s", c.full)
            prob = problem(
                P.PROBLEM_INTERNAL,
                "tool gate evaluation failed (blocked: fail closed)",
                base_uri=self.base_uri,
                tool=c.full,
            )
            await self._audit(
                c.handle, c.cap, c.server, c.tool, c.args, "denied", prob, None, c.ids,
                c.approvers, c.t0,
            )  # fmt: skip
            return None, self._error(prob, remediation="unavailable")
        c.skill = skill
        if d.allowed:
            return d, None
        return None, await self._tool_refused(c, d)

    async def _consume(self, c: Call, decision: Decision | None) -> types.CallToolResult | None:
        """Use up the call-scope grants right before the downstream call. None = go ahead."""
        if decision is None or not decision.consume or self.engine is None:
            return None
        denied = await self.engine.consume(decision, c.handle.request, c.tool_call)
        if denied is None:
            return None
        res = await self._tool_refused(c, denied, allow_task=False)
        assert isinstance(res, types.CallToolResult)
        return res

    async def _tool_refused(self, c: Call, d: Decision, *, allow_task: bool = True) -> CallResult:
        """Event + audit + model text for a denied or pending tool call (audited as "pending"
        when the call waits on an approval, "denied" otherwise). A pending call from a client
        that declared the tasks extension becomes a durable task (SEP-2663/2848); any other
        client gets the refusal and the session resumes when the approval is decided."""
        h, call = c.handle, c.tool_call
        text, prob = toolgate.refusal(c.full, d)
        try:
            h.emit("gate", **decision_summary(d), server=c.server, tool=c.full, kind="tool")
            if d.verdict is Verdict.PENDING:
                for data in toolgate.approval_events(d, call):
                    h.emit("approval_requested", **data)
        except Exception:
            log.exception("could not emit tool gate events")
        outcome = "pending" if d.verdict is Verdict.PENDING else "denied"
        await self._audit(
            h, c.cap, c.server, c.tool, c.args, outcome, prob, None, c.ids, c.approvers, c.t0
        )
        if d.verdict is Verdict.PENDING:
            aids = tuple(
                sorted(
                    {
                        o.result.approval_id
                        for o in d.outcomes
                        if o.result.verdict is Verdict.PENDING and o.result.approval_id
                    }
                )
            )
            if allow_task and c.tasks and aids:
                return await self.tasks.create(
                    c, kind="tool", name=c.full, approval_ids=aids, text=text
                )
            # No task support: the remedy (an approval) exists but nothing here lets the client
            # act on it; the session resumes by itself when it is decided.
            return self._result_error(text, denials.envelope("undisclosed"))
        return self._result_error(text, denials.envelope("unavailable"))

    # -- tasks/* ----------------------------------------------------------------------------

    def _require_tasks(self, ctx: Any) -> Capability:
        _, cap = self._binding(ctx)
        if not self.client_supports_tasks(ctx):
            raise MCPError(
                -32021,
                "Missing required client capability",
                {"requiredCapabilities": {"extensions": {TASKS_EXT: {}}}},
            )
        return cap

    async def _tasks_get(self, ctx: Any, params: TaskParams) -> dict[str, Any]:
        cap = self._require_tasks(ctx)
        return await self.tasks.get(cap, params.task_id)

    async def _tasks_update(self, ctx: Any, params: TaskParams) -> dict[str, Any]:
        cap = self._require_tasks(ctx)
        return await self.tasks.update(cap, params.task_id)

    async def _tasks_cancel(self, ctx: Any, params: TaskParams) -> dict[str, Any]:
        cap = self._require_tasks(ctx)
        return await self.tasks.cancel(cap, params.task_id)

    # -- helpers -----------------------------------------------------------------------

    @staticmethod
    def _result_error(text: str, meta: dict[str, Any] | None = None) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(text=text)], is_error=True, meta=meta
        )

    @staticmethod
    def _error_text(text: str) -> types.CallToolResult:
        return types.CallToolResult(content=[types.TextContent(text=text)], is_error=True)

    @staticmethod
    def _error(
        prob: Problem,
        *,
        waiting: bool = False,
        remediation: denials.Remediation | None = "unavailable",
        hints: list[dict[str, Any]] | None = None,
    ) -> types.CallToolResult:
        meta = denials.envelope(remediation, hints) if remediation else None
        return types.CallToolResult(
            content=[types.TextContent(text=model_text(prob, waiting=waiting))],
            is_error=True,
            meta=meta,
        )

    @staticmethod
    def _skill_for(handle: SessionHandle, full: str) -> str | None:
        for skill, patterns in handle.ledger.unlocked_by().items():
            if any(fnmatchcase(full, p.partition("(")[0].strip()) for p in patterns):
                return skill
        return None

    async def approvals_for(
        self, handle: SessionHandle, skill: str | None
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        return await self._approvals(handle, skill)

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


def _load_skill_tool() -> types.Tool:
    return types.Tool(
        name=LOAD_SKILL,
        description=(
            "Load a skill: runs its gates, unlocks the tools it declares, and returns its "
            "SKILL.md and file list. Call this before using a tool that says its skill is "
            "not loaded."
        ),
        input_schema={
            "type": "object",
            "properties": {"skill": {"type": "string", "description": "The skill's name."}},
            "required": ["skill"],
        },
    )


__all__ = ["LOAD_SKILL", "SKILLS", "Call", "Gateway", "McpTask", "Outcome", "args_digest"]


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
