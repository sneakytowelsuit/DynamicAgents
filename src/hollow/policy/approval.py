"""Approval material for AuthZEN re-evaluation (ARAP: https://github.com/openid/authzen, profile
"Access Request and Approval", draft 1).

hollow is its own Access Request Service: an approver decides through hollow's approval store.
On the next evaluation hollow hands that approval to the PDP at `context.approval` (`id`,
`approved_until`, and an optional opaque `state`). The PDP stays authoritative: it may deny
again. `state`, when the PDP entry has `approval_key_env`, is an HS256 JWT binding the approval to
the exact request (the hash of every evaluation in it, minus the approval itself), so a PDP can
verify it and an approval cannot be transplanted onto another call. The key is a secret shared
with the PDP; it is read from the environment variable the config names."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

ISSUER = "hollow"


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()


def binding_hash(entries: Sequence[Mapping[str, Any]]) -> str:
    """sha256 over the evaluations with `context.approval` removed (same on both sides)."""
    cleaned = []
    for e in entries:
        e = dict(e)
        ctx = {k: v for k, v in (e.get("context") or {}).items() if k != "approval"}
        if "context" in e:
            e["context"] = ctx
        cleaned.append(e)
    return hashlib.sha256(canonical(cleaned)).hexdigest()


def rfc3339(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def approval_object(
    approval_id: str,
    approved_until: float | None,
    entries: Sequence[Mapping[str, Any]],
    *,
    key: str | None,
    audience: str,
    facts: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The `context.approval` object (ARAP "Approval Result") plus `facts`: what hollow's own
    approval store knows (`decided_by`, `requested_by`, `scope`, `approver_min_level`,
    `approver_roles`). Facts are hollow server data, never client input; they are also signed
    into `state`, so a PDP that verifies the state can trust them. The PDP decides whether this
    approval suffices; it may deny again."""
    out: dict[str, Any] = {"id": approval_id, **(facts or {})}
    if approved_until is not None:
        out["approved_until"] = rfc3339(approved_until)
    if key:
        import jwt  # PyJWT, in the `server` extra

        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": audience,
            "sub": approval_id,
            "iat": now,
            "exp": int(approved_until) if approved_until else now + 300,
            "hollow_binding": binding_hash(entries),
            "facts": dict(facts or {}),
        }
        out["state"] = jwt.encode(claims, key, algorithm="HS256")
    return out


def verify_state(
    state: Any, key: str, *, approval_id: str, audience: str, entries: Sequence[Mapping[str, Any]]
) -> dict[str, Any] | None:
    """PDP side: the verified `facts` when `state` is a valid hollow approval for exactly these
    evaluations, else None."""
    import jwt

    if not isinstance(state, str):
        return None
    try:
        claims = jwt.decode(
            state, key, algorithms=["HS256"], audience=audience, issuer=ISSUER,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )  # fmt: skip
    except jwt.PyJWTError:
        return None
    if claims.get("sub") != approval_id or claims.get("hollow_binding") != binding_hash(entries):
        return None
    facts = claims.get("facts")
    return facts if isinstance(facts, dict) else {}
