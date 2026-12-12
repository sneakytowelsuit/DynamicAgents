"""COAZ-style mapping of a hollow gate evaluation to an AuthZEN request.

Follows the COAZ-MCP binding (draft 1, https://github.com/openid/authzen/blob/main/profiles/
authzen-coaz-mcp-binding-1_0.md): a mapping is `{"evaluation": {...}}` or `{"evaluations":
{...}}`; a string starting with `$` is an expression over `params` (the MCP `tools/call` params:
`name`, `arguments`) and `token`; `$$` escapes a literal `$`; `.?` selects an optional member.

Where hollow differs on purpose (docs/policy-authzen.md):

* The mapping is written by the OPERATOR in hollow.yaml, never taken from a downstream server's
  `tools/list`. COAZ warns that a server-authored mapping is authored by the party being
  authorized.
* The subject is always built from trusted context (`RequestContext.trusted`, `principal`,
  `rbac`). A mapping may not add subject attributes; `subject.id`, if given, must resolve to the
  trusted subject (COAZ's verification), anything else is a mapping error.
* `token` is hollow's trusted view of the principal (`sub`, `roles`, `level` plus the validated
  IdP claims the web layer put on the principal), not a raw access token.
* Expressions: the path subset (`$params.arguments.id`, `$params.arguments["customer-id"]`,
  `$token.?client_id`) is built in. Anything else (conditionals, arithmetic) needs the optional
  `cel-python` package (`pip install 'hollow[policy]'`); without it such a mapping is rejected
  when the config loads, never silently ignored.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from hollow.core.types import GateContext, RequestContext, Stage

#: context members hollow owns; a mapping cannot set them.
RESERVED_CONTEXT = frozenset({"session_id", "stage", "agent", "approval", "client_hints"})
AGENT_ID = "hollow-agent"
MAX_VALUE_CHARS = 4000
MAX_CLIENT_HINTS_CHARS = 2000


class MappingError(ValueError):
    """The mapping could not be resolved. The message is hollow's own wording plus the operator's
    expression text; it never contains request data."""


class _Absent:
    def __repr__(self) -> str:  # pragma: no cover
        return "ABSENT"


ABSENT = _Absent()

_ROOTS = {"params", "token"}
_SEGMENT = re.compile(
    r"""\.(?P<opt>\?)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)
        |\[\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<idx>\d+))\s*\]""",
    re.VERBOSE,
)
_ROOT = re.compile(r"(params|token)")


@dataclass(frozen=True)
class PathExpr:
    root: str
    steps: tuple[tuple[str | int, bool], ...]  # (key or index, optional)
    text: str

    def evaluate(self, env: Mapping[str, Any]) -> Any:
        cur: Any = env[self.root]
        for key, optional in self.steps:
            try:
                if isinstance(key, int):
                    cur = cur[key]
                elif isinstance(cur, Mapping):
                    cur = cur[key]
                else:
                    raise KeyError(key)
            except (KeyError, IndexError, TypeError):
                if optional:
                    return ABSENT
                raise MappingError(f"expression '{self.text}': no such member '{key}'") from None
        return cur

    def argument_fields(self) -> tuple[str, ...]:
        if self.root == "params" and len(self.steps) >= 2 and self.steps[0][0] == "arguments":
            first = self.steps[1][0]
            if isinstance(first, str):
                return (first,)
        return ()


def parse_path(text: str) -> PathExpr | None:
    """`$params.arguments.id` -> PathExpr; None when the text is not a pure path (then CEL)."""
    body = text[1:]
    m = _ROOT.match(body)
    if not m:
        return None
    pos = m.end()
    steps: list[tuple[str | int, bool]] = []
    while pos < len(body):
        seg = _SEGMENT.match(body, pos)
        if not seg:
            return None
        if seg.group("name") is not None:
            steps.append((seg.group("name"), bool(seg.group("opt"))))
        elif seg.group("idx") is not None:
            steps.append((int(seg.group("idx")), False))
        else:
            steps.append(
                (seg.group("dq") if seg.group("dq") is not None else seg.group("sq"), False)
            )
        pos = seg.end()
    return PathExpr(m.group(1), tuple(steps), text)


@functools.lru_cache(maxsize=512)
def _cel_program(expr: str) -> Any:
    try:
        import celpy
    except ImportError:
        raise MappingError(
            f"expression '${expr}' needs the optional cel-python package "
            "(pip install 'hollow[policy]'); only plain paths work without it"
        ) from None
    try:
        env = celpy.Environment()
        return env.program(env.compile(expr))
    except Exception:
        raise MappingError(f"expression '${expr}' is not valid CEL") from None


def _eval_cel(expr: str, env: Mapping[str, Any]) -> Any:
    import celpy

    prog = _cel_program(expr)
    try:
        out = prog.evaluate({k: celpy.json_to_cel(v) for k, v in env.items()})
        return json.loads(json.dumps(out, cls=celpy.CELJSONEncoder))
    except Exception:
        raise MappingError(f"expression '${expr}' failed to evaluate") from None


def evaluate_string(text: str, env: Mapping[str, Any]) -> Any:
    """Literal, `$$`-escaped literal, or expression. May return ABSENT (optional member)."""
    if not text.startswith("$"):
        return text
    if text.startswith("$$"):
        return text[1:]
    path = parse_path(text)
    if path is not None:
        return path.evaluate(env)
    return _eval_cel(text[1:], env)


def check_string(text: str) -> None:
    """Load-time check of one template string (raises MappingError)."""
    if text.startswith("$") and not text.startswith("$$") and parse_path(text) is None:
        _cel_program(text[1:])


def resolve(node: Any, env: Mapping[str, Any]) -> Any:
    """Resolve every string in a template; dict members whose value is ABSENT are omitted."""
    if isinstance(node, str):
        return evaluate_string(node, env)
    if isinstance(node, Mapping):
        out = {}
        for k, v in node.items():
            r = resolve(v, env)
            if r is not ABSENT:
                out[str(k)] = r
        return out
    if isinstance(node, list):
        return [r for r in (resolve(v, env) for v in node) if r is not ABSENT]
    return node


def _walk_strings(node: Any):
    if isinstance(node, str):
        yield node
    elif isinstance(node, Mapping):
        for v in node.values():
            yield from _walk_strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_strings(v)


_ARG_REF = re.compile(r"""params\.arguments(?:\.\??([A-Za-z_]\w*)|\[\s*["']([^"']+)["']\s*\])""")


def argument_fields(mapping: Mapping[str, Any]) -> tuple[str, ...]:
    """Top-level tool argument names the mapping reads, in first-seen order. Exact for path
    expressions; a best-effort scan for CEL expressions."""
    names: list[str] = []
    for s in _walk_strings(mapping):
        if not s.startswith("$") or s.startswith("$$"):
            continue
        path = parse_path(s)
        if path is not None:
            names.extend(path.argument_fields())
        else:
            names.extend(a or b for a, b in _ARG_REF.findall(s))
    return tuple(dict.fromkeys(names))


# -- validation -----------------------------------------------------------------------------

_ENTRY_KEYS = {"subject", "action", "resource", "context"}


def _check_entity(entity: Any, where: str, required: Sequence[str]) -> None:
    if not isinstance(entity, Mapping):
        raise MappingError(f"{where} must be an object")
    for r in required:
        if r not in entity:
            raise MappingError(f"{where} needs '{r}'")
    for k in entity:
        if k not in ("type", "id", "name", "properties"):
            raise MappingError(f"{where}: unknown member '{k}'")


def _check_subject(subject: Any, where: str) -> None:
    if subject is None:
        return
    if not isinstance(subject, Mapping):
        raise MappingError(f"{where} must be an object")
    extra = set(subject) - {"type", "id"}
    if extra:
        raise MappingError(
            f"{where}: hollow builds the subject from trusted context; only 'type' and 'id' "
            f"may be given, not {sorted(extra)}"
        )
    if "id" in subject and subject["id"] != "$token.sub":
        raise MappingError(f"{where}.id may only be '$token.sub' (the trusted subject)")
    if "type" in subject and (
        not isinstance(subject["type"], str) or subject["type"].startswith("$")
    ):
        raise MappingError(f"{where}.type must be a literal string")


def _check_context(ctx: Any, where: str) -> None:
    if ctx is None:
        return
    if not isinstance(ctx, Mapping):
        raise MappingError(f"{where} must be an object")
    clash = sorted(set(ctx) & RESERVED_CONTEXT)
    if clash:
        raise MappingError(f"{where}: {clash} are set by hollow and cannot be mapped")


def validate_mapping(mapping: Any) -> None:
    """Raise MappingError when the mapping is malformed (COAZ: one envelope key) or uses a
    forbidden construct (a subject other than the trusted one, hollow-owned context members) or
    an expression that cannot be compiled."""
    if not isinstance(mapping, Mapping) or len(mapping) != 1:
        raise MappingError("x-authzen-mapping needs exactly one of 'evaluation' or 'evaluations'")
    (envelope, body), *_ = mapping.items()
    if envelope == "evaluation":
        if not isinstance(body, Mapping):
            raise MappingError("'evaluation' must be an object")
        extra = set(body) - _ENTRY_KEYS
        if extra:
            raise MappingError(f"evaluation: unknown member(s) {sorted(extra)}")
        _check_subject(body.get("subject"), "evaluation.subject")
        _check_context(body.get("context"), "evaluation.context")
        if "action" in body:
            _check_entity(body["action"], "evaluation.action", ["name"])
        if "resource" in body:
            _check_entity(body["resource"], "evaluation.resource", ["type", "id"])
    elif envelope == "evaluations":
        if not isinstance(body, Mapping):
            raise MappingError("'evaluations' must be an object")
        extra = set(body) - (_ENTRY_KEYS | {"evaluations", "options"})
        if extra:
            raise MappingError(f"evaluations: unknown member(s) {sorted(extra)}")
        _check_subject(body.get("subject"), "evaluations.subject")
        _check_context(body.get("context"), "evaluations.context")
        entries = body.get("evaluations")
        if not isinstance(entries, list) or not entries:
            raise MappingError("evaluations.evaluations must be a non-empty list")
        for i, e in enumerate(entries):
            if not isinstance(e, Mapping):
                raise MappingError(f"evaluations[{i}] must be an object")
            if "subject" in e:  # COAZ: identity smuggling
                raise MappingError(f"evaluations[{i}] must not set 'subject'")
            extra = set(e) - _ENTRY_KEYS
            if extra:
                raise MappingError(f"evaluations[{i}]: unknown member(s) {sorted(extra)}")
            _check_context(e.get("context"), f"evaluations[{i}].context")
            if "action" in e:
                _check_entity(e["action"], f"evaluations[{i}].action", ["name"])
            elif "action" not in body:
                raise MappingError(f"evaluations[{i}] needs an action (none at top level)")
            if "resource" in e:
                _check_entity(e["resource"], f"evaluations[{i}].resource", ["type", "id"])
            elif "resource" not in body:
                raise MappingError(f"evaluations[{i}] needs a resource (none at top level)")
        sem = (body.get("options") or {}).get("evaluations_semantic", "execute_all")
        if sem not in ("execute_all", "deny_on_first_deny", "permit_on_first_permit"):
            raise MappingError(f"unknown evaluations_semantic {sem!r}")
        if sem == "permit_on_first_permit":
            raise MappingError("permit_on_first_permit would let one entry permit the call")
    else:
        raise MappingError(f"unknown mapping envelope {envelope!r}")
    for s in _walk_strings(mapping):
        check_string(s)


# -- building the request -------------------------------------------------------------------


def _json_safe(value: Any, limit: int = MAX_VALUE_CHARS) -> Any:
    try:
        text = json.dumps(value, default=str, sort_keys=True)
        out = json.loads(text)
    except (TypeError, ValueError):
        text = repr(value)
        out = text
    if len(text) > limit:
        raise MappingError("a mapped value is too large to send to the policy server")
    return out


def trusted_subject(ctx: RequestContext, attributes: Sequence[str] = ()) -> dict[str, Any]:
    """The AuthZEN subject, from trusted context only: `trusted.subject`/`roles` (else the
    authenticated principal), the level from the operator's RBAC hierarchy, plus the operator's
    explicitly listed `trusted_attributes`. Never anything from `ctx.policy.client_hints`, the
    prompt or tool arguments."""
    trusted = ctx.trusted
    sub = str(trusted.get("subject") or ctx.principal.subject)
    raw_roles = trusted.get("roles")
    roles = frozenset(raw_roles) if raw_roles is not None else ctx.principal.roles
    props: dict[str, Any] = {
        "roles": sorted(ctx.rbac.expand(roles)),
        "level": ctx.rbac.level_of(roles),
    }
    for name in attributes:
        if name in trusted and name not in ("subject", "roles"):
            props[name] = _json_safe(trusted[name])
    return {
        "type": "user",
        "id": sub,
        "properties": {k: v for k, v in props.items() if v is not None},
    }


def _bare_tool(name: str, server: str | None) -> str:
    prefix = f"mcp__{server}__" if server else ""
    return name[len(prefix) :] if prefix and name.startswith(prefix) else name


def _default_action(gctx: GateContext) -> dict[str, Any]:
    if gctx.stage is Stage.TOOL and gctx.tool is not None:
        return {
            "name": "tools/call",  # COAZ-MCP default mapping for tools/call
            "properties": {"stage": gctx.stage.value, "tool": gctx.tool.name},
        }
    names = {
        Stage.LOAD: "skills/load",
        Stage.ROUTE: "skills/route",
        Stage.PRECONDITION: "hollow/precondition",
    }
    return {
        "name": names.get(gctx.stage, f"hollow/{gctx.stage.value}"),
        "properties": {"stage": gctx.stage.value},
    }


def _default_resource(gctx: GateContext) -> dict[str, Any]:
    skill = gctx.skill
    skill_props: dict[str, Any] = {}
    if skill is not None:
        skill_props = {
            "skill": skill.name,
            "skill_source": skill.source,
            **({"skill_digest": skill.digest} if skill.digest else {}),
        }
    if gctx.stage is Stage.TOOL and gctx.tool is not None:
        call = gctx.tool
        return {
            "type": "tool",
            "id": _bare_tool(call.name, call.server),  # COAZ default: resource.id = params.name
            "properties": {
                "full_name": call.name,
                **({"server": call.server} if call.server else {}),
                **skill_props,
            },
        }
    if skill is not None:
        return {
            "type": "skill",
            "id": skill.name,
            "properties": {
                "source": skill.source,
                **({"digest": skill.digest} if skill.digest else {}),
            },
        }
    return {"type": "agent", "id": AGENT_ID}


def _env(gctx: GateContext, subject: Mapping[str, Any]) -> dict[str, Any]:
    call = gctx.tool
    params: dict[str, Any] = {"name": None, "arguments": {}}
    if call is not None:
        params = {
            "name": _bare_tool(call.name, call.server),
            "full_name": call.name,
            "server": call.server,
            "arguments": _json_safe(dict(call.args), 10 * MAX_VALUE_CHARS),
        }
    token: dict[str, Any] = {k: v for k, v in dict(gctx.request.principal.claims).items()}
    token.update(
        sub=subject["id"],
        roles=subject["properties"].get("roles", []),
        level=subject["properties"].get("level"),
    )
    return {"params": params, "token": _json_safe(token, 10 * MAX_VALUE_CHARS)}


@dataclass(frozen=True)
class PdpRequest:
    """What goes on the wire. `evaluations` set -> POST the Access Evaluations API, else
    POST the Access Evaluation API with `body`."""

    body: dict[str, Any]
    batch: bool = False

    def entries(self) -> list[dict[str, Any]]:
        """The same decisions as single Access Evaluation bodies (defaults applied)."""
        if not self.batch:
            return [self.body]
        top = {k: v for k, v in self.body.items() if k in _ENTRY_KEYS}
        out = []
        for e in self.body["evaluations"]:
            merged = {**top, **{k: v for k, v in e.items() if k != "context"}}
            if "context" in top or "context" in e:
                merged["context"] = {**top.get("context", {}), **e.get("context", {})}
            out.append(merged)
        return out


def build_request(
    gctx: GateContext,
    mapping: Mapping[str, Any] | None,
    *,
    subject_attributes: Sequence[str] = (),
    send_client_hints: bool = False,
    approval: Mapping[str, Any] | None = None,
) -> PdpRequest:
    """AuthZEN request for one gate evaluation. Subject and the hollow-owned context members
    always come from hollow; `mapping` (operator config, tools only) shapes the rest."""
    req = gctx.request
    subject = trusted_subject(req, subject_attributes)
    env = _env(gctx, subject)
    owned: dict[str, Any] = {
        "session_id": req.session_id,
        "stage": gctx.stage.value,
        "agent": AGENT_ID,
    }
    if send_client_hints and req.policy.client_hints:
        # UNTRUSTED caller input, labelled as such. Policies must never grant on it.
        hints = _json_safe(dict(req.policy.client_hints), MAX_CLIENT_HINTS_CHARS)
        owned["client_hints"] = hints
    if approval is not None:
        owned["approval"] = dict(approval)

    declared = (mapping or {}).get("evaluation") or (mapping or {}).get("evaluations")
    batch = bool(mapping and "evaluations" in mapping)

    def entity(
        name: str, default: dict[str, Any], tmpl: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        if tmpl is None:
            return default
        out = resolve(tmpl, env)
        for key in ("type", "id", "name"):
            if key in out and not isinstance(out[key], str):
                raise MappingError(f"{name}.{key} must resolve to a string")
        return out

    def common(tmpl: Mapping[str, Any]) -> dict[str, Any]:
        sub_tmpl = tmpl.get("subject") or {}
        if "id" in sub_tmpl and evaluate_string(sub_tmpl["id"], env) != subject["id"]:
            raise MappingError("subject.id does not match the trusted subject")
        out_subject = {**subject, "type": sub_tmpl.get("type", subject["type"])}
        ctx = resolve(tmpl.get("context") or {}, env)
        return {"subject": out_subject, "context": {**ctx, **owned}}

    if declared is None:
        body = {
            "subject": subject,
            "action": _default_action(gctx),
            "resource": _default_resource(gctx),
            "context": owned,
        }
        return PdpRequest(body)
    if not batch:
        base = common(declared)
        body = {
            **base,
            "action": entity("action", _default_action(gctx), declared.get("action")),
            "resource": entity("resource", _default_resource(gctx), declared.get("resource")),
        }
        return PdpRequest(body)
    base = common(declared)
    entries = []
    for e in declared["evaluations"]:
        item: dict[str, Any] = {}
        if "action" in e:
            item["action"] = entity("action", {}, e["action"])
        if "resource" in e:
            item["resource"] = entity("resource", {}, e["resource"])
        if "context" in e:
            item["context"] = resolve(e["context"], env)
        entries.append(item)
    body = {**base, "evaluations": entries}
    for k in ("action", "resource"):
        if k in declared:
            body[k] = entity(k, {}, declared[k])
    if "options" in declared:
        body["options"] = dict(declared["options"])
    return PdpRequest(body, batch=True)
