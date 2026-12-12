"""JSON (de)serialisation of core dataclasses, shared by the Postgres stores (jsonb columns)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from hollow.core.types import ApproverPolicy, Policy, Principal


def dumps(value: Any) -> str:
    """json.dumps that is strict about structure (TypeError on e.g. a set) but not about leaves."""
    return json.dumps(value, default=_default)


def _default(o: Any) -> Any:
    # Only datetimes/paths/enums etc. are stringified; sets/objects stay errors on purpose so a
    # bad outbox payload fails loudly (and rolls back the transaction) instead of being mangled.
    from datetime import date, datetime
    from enum import Enum
    from pathlib import PurePath

    if isinstance(o, datetime | date):
        return o.isoformat()
    if isinstance(o, PurePath):
        return str(o)
    if isinstance(o, Enum):
        return o.value
    raise TypeError(f"not JSON serialisable: {type(o).__name__}")


def principal_to_json(p: Principal) -> dict[str, Any]:
    return {
        "subject": p.subject,
        "name": p.name,
        "email": p.email,
        "roles": sorted(p.roles),
        "claims": dict(p.claims),
    }


def principal_from_json(d: Mapping[str, Any]) -> Principal:
    return Principal(
        subject=d["subject"],
        name=d.get("name"),
        email=d.get("email"),
        roles=frozenset(d.get("roles", ())),
        claims=dict(d.get("claims", {})),
    )


def policy_to_json(p: Policy) -> dict[str, Any]:
    return {
        "allow_skills": list(p.allow_skills),
        "deny_skills": list(p.deny_skills),
        "client_hints": dict(p.client_hints),
    }


def policy_from_json(d: Mapping[str, Any]) -> Policy:
    return Policy(
        allow_skills=tuple(d.get("allow_skills", ("*",))),
        deny_skills=tuple(d.get("deny_skills", ())),
        client_hints=dict(d.get("client_hints") or d.get("attributes") or {}),
    )


def approvers_to_json(a: ApproverPolicy) -> dict[str, Any]:
    return {"roles": sorted(a.roles), "min_level": a.min_level, "allow_self": a.allow_self}


def approvers_from_json(d: Mapping[str, Any]) -> ApproverPolicy:
    return ApproverPolicy(
        roles=frozenset(d.get("roles", ())),
        min_level=d.get("min_level"),
        allow_self=bool(d.get("allow_self", False)),
    )
