"""JSON (de)serialization of InvokeRequest for the REST runtime contract."""

from __future__ import annotations

from typing import Any

from hollow.core.types import InvokeKind, InvokeRequest, Policy, Principal
from hollow.host.errors import BadRequest


def principal_to_json(p: Principal) -> dict[str, Any]:
    return {
        "subject": p.subject,
        "name": p.name,
        "email": p.email,
        "roles": sorted(p.roles),
        "claims": dict(p.claims),
    }


def request_to_json(r: InvokeRequest) -> dict[str, Any]:
    pol = r.policy
    return {
        "kind": r.kind.value,
        "session_id": r.session_id,
        "request_id": r.request_id,
        "principal": principal_to_json(r.principal),
        "prompt": r.prompt,
        "policy": None
        if pol is None
        else {
            "allow_skills": list(pol.allow_skills),
            "deny_skills": list(pol.deny_skills),
            "client_hints": dict(pol.client_hints),
        },
        "approval_id": r.approval_id,
        "user_token": r.user_token,
    }


def request_from_json(d: dict[str, Any], *, session_id: str | None = None) -> InvokeRequest:
    try:
        p = d["principal"]
        pol = d.get("policy")
        sid = d.get("session_id") or session_id
        if session_id and d.get("session_id") and d["session_id"] != session_id:
            raise BadRequest("session id in body and header differ")
        if not sid:
            raise BadRequest("missing session id")
        return InvokeRequest(
            kind=InvokeKind(d.get("kind", "message")),
            session_id=str(sid),
            request_id=str(d["request_id"]),
            principal=Principal(
                subject=str(p["subject"]),
                name=p.get("name"),
                email=p.get("email"),
                roles=frozenset(p.get("roles") or ()),
                claims=dict(p.get("claims") or {}),
            ),
            prompt=d.get("prompt"),
            policy=None
            if not pol
            else Policy(
                allow_skills=tuple(pol.get("allow_skills") or ("*",)),
                deny_skills=tuple(pol.get("deny_skills") or ()),
                client_hints=dict(pol.get("client_hints") or pol.get("attributes") or {}),
            ),
            approval_id=d.get("approval_id"),
            user_token=d.get("user_token"),
        )
    except BadRequest:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise BadRequest(f"malformed invoke request: {type(e).__name__}: {e}") from e
