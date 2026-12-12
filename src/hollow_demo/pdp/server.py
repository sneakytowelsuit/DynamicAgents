"""Demo AuthZEN 1.0 PDP backed by Cedar (cedarpy). Run:  hollow-pdp   (python -m hollow_demo.pdp)

Implements the Access Evaluation and Access Evaluations APIs and PDP metadata
(`/.well-known/authzen-configuration`), plus the requestable-denial and approval-verification
parts of the AuthZEN access request profile (ARAP draft 1) that hollow uses:

* a denial the subject may ask approval for carries `context.access_request`;
* `context.approval` is honoured only when its signed `state` verifies (shared secret
  `PDP_APPROVAL_KEY`) and binds to exactly this request; then the Cedar context has
  `approval_verified: true`.

Environment: PDP_PORT (8302), PDP_HOST, PDP_POLICIES (demo/policies), PDP_PUBLIC_URL (the PDP
identifier in metadata, default http://localhost:<port>), PDP_BEARER (require this bearer token),
PDP_APPROVAL_KEY (secret shared with hollow's `approval_key_env`). DEMO ONLY.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from hollow.policy.approval import rfc3339, verify_state
from hollow.policy.mapping import PdpRequest

log = logging.getLogger("hollow_demo.pdp")

_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
REQUEST_TTL_S = 300
AUDIENCE = os.environ.get("PDP_AUDIENCE", "cedar-demo")


class BadRequest(ValueError):
    pass


def _type_name(raw: Any, what: str) -> str:
    if not isinstance(raw, str) or not _NAME.match(raw):
        raise BadRequest(f"{what}.type must be an identifier")
    return raw[0].upper() + raw[1:]


def _cedar_value(v: Any) -> Any:
    """JSON -> a value Cedar accepts (no null, no floats)."""
    if isinstance(v, dict):
        return {k: _cedar_value(x) for k, x in v.items() if x is not None}
    if isinstance(v, list):
        return [_cedar_value(x) for x in v if x is not None]
    if isinstance(v, float):
        return int(v) if v.is_integer() else str(v)
    return v


def _entity(kind: str, ident: str, attrs: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "uid": {"type": kind, "id": ident},
        "attrs": _cedar_value(attrs or {}),
        "parents": [],
    }


def _field(req: dict[str, Any], key: str, *members: str) -> dict[str, Any]:
    obj = req.get(key)
    if not isinstance(obj, dict) or any(not isinstance(obj.get(m), str) for m in members):
        raise BadRequest(f"{key} needs {', '.join(members)}")
    return obj


class CedarPdp:
    def __init__(self, policies: Path, approval_key: str | None = None, audience: str = AUDIENCE):
        self.policies = policies
        self.approval_key = approval_key
        self.audience = audience  # hollow's name for this PDP (`policy.pdps` key)

    def _policy_text(self) -> str:
        files = sorted(self.policies.glob("*.cedar"))
        if not files:
            raise RuntimeError("no policies found")
        return "\n".join(f.read_text() for f in files)

    def evaluate(self, req: dict[str, Any], entries: list[dict[str, Any]] | None = None) -> dict:
        import cedarpy

        subject = _field(req, "subject", "type", "id")
        action = _field(req, "action", "name")
        resource = _field(req, "resource", "type", "id")
        ctx = dict(req.get("context") or {})
        approval = ctx.pop("approval", None)
        ctx.pop("client_hints", None)  # untrusted by contract: never visible to policies
        facts: dict[str, Any] | None = None
        if isinstance(approval, dict) and self.approval_key:
            facts = verify_state(
                approval.get("state"),
                self.approval_key,
                approval_id=str(approval.get("id")),
                audience=self.audience,
                entries=entries if entries is not None else [req],
            )
        verified = facts is not None
        ctx["approval_verified"] = verified
        # Only values from the verified, signed state reach the policy; "" when there is none.
        ctx["approval_scope"] = str((facts or {}).get("scope", ""))
        ctx["approval_min_level"] = str((facts or {}).get("approver_min_level", ""))
        ptype = _type_name(subject["type"], "subject")
        rtype = _type_name(resource["type"], "resource")
        entities = [
            _entity(ptype, subject["id"], subject.get("properties")),
            _entity(rtype, resource["id"], resource.get("properties")),
        ]
        text = self._policy_text()

        def ask(name: str) -> Any:
            return cedarpy.is_authorized(
                {
                    "principal": f"{ptype}::{json.dumps(subject['id'])}",
                    "action": f"Action::{json.dumps(name)}",
                    "resource": f"{rtype}::{json.dumps(resource['id'])}",
                    "context": _cedar_value(ctx),
                },
                text,
                entities,
            )

        result = ask(action["name"])
        if result.diagnostics.errors:
            log.info("cedar evaluation errors (treated as no match): %s", result.diagnostics.errors)
        if result.decision == cedarpy.Decision.Allow:
            return {"decision": True, "context": {"reasons": list(result.diagnostics.reasons)}}
        out: dict[str, Any] = {
            "evaluation_id": f"eval_{uuid.uuid4().hex}",
            "evaluated_at": rfc3339(time.time()),
        }
        if isinstance(approval, dict):
            out["next_action"] = "none"
            out["reason"] = "policy_denied" if verified else "approval_unverifiable"
            return {"decision": False, "context": out}
        asked = ask(f"request:{action['name']}")
        if asked.decision == cedarpy.Decision.Allow:
            ann = self._annotations(text, list(asked.diagnostics.reasons))
            out["reason"] = "approval_required"
            out["reason_user"] = ann.get("reason_user", "This needs approval.")
            out["access_request"] = {
                "expires_at": rfc3339(time.time() + REQUEST_TTL_S),
                **({"template": ann["template"]} if "template" in ann else {}),
                "display": {"title": "Request approval", "description": out["reason_user"]},
            }
        else:
            out["reason"] = "policy_denied"
            out["reason_user"] = "Denied by policy."
        return {"decision": False, "context": out}

    @staticmethod
    def _annotations(text: str, policy_ids: list[str]) -> dict[str, str]:
        import cedarpy

        policies = json.loads(cedarpy.policies_to_json_str(text))["staticPolicies"]
        merged: dict[str, str] = {}
        for pid in policy_ids:
            merged.update(policies.get(pid, {}).get("annotations", {}))
        return merged


def create_app(pdp: CedarPdp | None = None) -> Starlette:
    env = os.environ
    port = env.get("PDP_PORT", "8302")
    public = env.get("PDP_PUBLIC_URL", f"http://localhost:{port}").rstrip("/")
    bearer = env.get("PDP_BEARER")
    pdp = pdp or CedarPdp(
        Path(env.get("PDP_POLICIES", "demo/policies")), env.get("PDP_APPROVAL_KEY") or None
    )

    def reply(request: Request, body: Any, status: int = 200) -> Response:
        headers = {}
        if rid := request.headers.get("x-request-id"):
            headers["X-Request-ID"] = rid
        if isinstance(body, str):
            return Response(body, status_code=status, headers=headers, media_type="text/plain")
        return JSONResponse(body, status_code=status, headers=headers)

    async def guarded(request: Request) -> tuple[dict[str, Any] | None, Response | None]:
        if bearer:
            given = request.headers.get("authorization", "")
            if not hmac.compare_digest(given.encode(), f"Bearer {bearer}".encode()):
                return None, reply(request, "unauthorized", 401)
        try:
            body = await request.json()
        except ValueError:
            return None, reply(request, "body must be JSON", 400)
        if not isinstance(body, dict):
            return None, reply(request, "body must be a JSON object", 400)
        return body, None

    async def evaluation(request: Request) -> Response:
        body, err = await guarded(request)
        if err or body is None:
            return err  # type: ignore[return-value]
        try:
            return reply(request, pdp.evaluate(body))
        except BadRequest as e:
            return reply(request, str(e), 400)

    async def evaluations(request: Request) -> Response:
        body, err = await guarded(request)
        if err or body is None:
            return err  # type: ignore[return-value]
        try:
            items = body.get("evaluations")
            if not isinstance(items, list) or not items:  # backwards compatible single request
                return reply(request, pdp.evaluate(body))
            entries = PdpRequest(body, batch=True).entries()
            semantic = (body.get("options") or {}).get("evaluations_semantic", "execute_all")
            out = []
            for e in entries:
                d = pdp.evaluate(e, entries)
                out.append(d)
                if semantic == "deny_on_first_deny" and not d["decision"]:
                    break
            return reply(request, {"evaluations": out})
        except BadRequest as e:
            return reply(request, str(e), 400)

    async def metadata(request: Request) -> Response:
        return JSONResponse(
            {
                "policy_decision_point": public,
                "access_evaluation_endpoint": f"{public}/access/v1/evaluation",
                "access_evaluations_endpoint": f"{public}/access/v1/evaluations",
            }
        )

    async def healthz(request: Request) -> Response:
        return JSONResponse({"ok": True})

    return Starlette(
        routes=[
            Route("/access/v1/evaluation", evaluation, methods=["POST"]),
            Route("/access/v1/evaluations", evaluations, methods=["POST"]),
            Route("/.well-known/authzen-configuration", metadata),
            Route("/healthz", healthz),
        ]
    )


def main() -> None:
    env = os.environ
    uvicorn.run(
        create_app(),
        host=env.get("PDP_HOST", "127.0.0.1"),
        port=int(env.get("PDP_PORT", "8302")),
        log_level=env.get("PDP_LOG_LEVEL", "info"),
    )


if __name__ == "__main__":
    main()
