"""RFC 9457 over HTTP for both FastAPI apps (control plane and runtime): one set of exception
handlers so every 4xx/5xx is `application/problem+json`.

`instance` is a `urn:uuid:` per occurrence; 5xx responses log it next to the traceback so a
user-quoted instance finds the server log line. Internals are never put in the body.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from hollow.core import problems as P
from hollow.core.rbac import ApprovalForbidden
from hollow.core.types import PROBLEM_MEDIA_TYPE, Problem
from hollow.host.errors import Busy, HostError

log = logging.getLogger(__name__)
RETRY_AFTER_S = 5


class ProblemError(Exception):
    """Raise anywhere in a request to answer with this Problem (and optional headers)."""

    def __init__(self, problem: Problem, headers: Mapping[str, str] | None = None):
        super().__init__(problem.detail or problem.title)
        self.problem = problem
        self.headers = dict(headers or {})


def problem_response(problem: Problem, headers: Mapping[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        jsonable_encoder(problem.to_dict()),
        status_code=problem.status or 500,
        media_type=PROBLEM_MEDIA_TYPE,
        headers=dict(headers or {}),
    )


def install_problem_handlers(app: FastAPI, base_uri: str = P.DEFAULT_BASE_URI) -> None:
    app.state.problem_base_uri = base_uri

    def base() -> str:
        return getattr(app.state, "problem_base_uri", None) or base_uri

    @app.exception_handler(ProblemError)
    async def _problem(_: Request, exc: ProblemError) -> JSONResponse:
        return problem_response(exc.problem, exc.headers)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        if exc.status_code in (404, 405) and detail in ("Not Found", "Method Not Allowed"):
            detail = ""  # starlette's boilerplate; the title already says it
        prob = P.http_problem(exc.status_code, detail or None, base_uri=base())
        return problem_response(prob, exc.headers)  # keeps WWW-Authenticate / Allow

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {
                "loc": ".".join(str(x) for x in e.get("loc", ())),
                "msg": e.get("msg"),
                "type": e.get("type"),
            }
            for e in exc.errors()
        ]
        first = errors[0] if errors else None
        detail = (
            f"{len(errors)} validation error(s); first: {first['loc']}: {first['msg']}"
            if first
            else "request validation failed"
        )
        return problem_response(P.validation(detail, errors, base_uri=base()))

    @app.exception_handler(ApprovalForbidden)
    async def _forbidden(_: Request, exc: ApprovalForbidden) -> JSONResponse:
        return problem_response(P.forbidden(str(exc), base_uri=base()))

    @app.exception_handler(HostError)
    async def _host(_: Request, exc: HostError) -> JSONResponse:
        headers = {"x-amzn-ErrorType": type(exc).__name__}
        if isinstance(exc, Busy):
            prob = P.busy(str(exc) or "a turn is already running", base_uri=base())
            headers["Retry-After"] = str(prob.extensions.get("retry_after_s", RETRY_AFTER_S))
            return problem_response(prob, headers)
        return problem_response(
            P.http_problem(exc.http_status, str(exc) or None, base_uri=base()), headers
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        prob = P.internal(base_uri=base())
        log.error(
            "unhandled error on %s %s (instance %s)",
            request.method,
            request.url.path,
            prob.instance,
            exc_info=exc,
        )
        return problem_response(prob)


def busy_headers(problem: Problem) -> dict[str, str]:
    return {"Retry-After": str(problem.extensions.get("retry_after_s", RETRY_AFTER_S))}


def describe(slug: str, registry: Any | None) -> dict[str, Any] | None:
    """Documentation for GET /api/problems/{slug}."""
    if slug not in P.CATALOG:
        return None
    title, status, doc = P.CATALOG[slug]
    out: dict[str, Any] = {"slug": slug, "title": title, "status": status, "description": doc}
    if slug.startswith(("gate-", "policy", "approval", "gates-")) and registry is not None:
        out["gates"] = [
            {
                "name": n,
                "on_deny": spec.on_deny.value,
                "description": spec.description,
            }
            for n in registry.names()
            if (spec := registry.get(n)) is not None
        ]
    return out
