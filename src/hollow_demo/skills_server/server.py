"""Demo skills MCP server implementing SEP-2640 (server side) over streamable HTTP at /mcp.

Skills are read from a directory on every request (`SKILLS_DIR`, default `demo/remote-skills`):
`<dir>/<skill-name>/SKILL.md` plus supporting files. Editing a file there publishes a new version:
the next `skills/list` carries new sha256 digests. Run:  python -m hollow_demo.skills_server

Auth (`SKILLS_AUTH`): `jwt` (default) validates a Keycloak access token like the tickets server
(issuer + `SKILLS_AUDIENCE`); `none` serves anyone (tests, local experiments).
"""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
from typing import Any

import mcp_types as types
import uvicorn
import yaml
from mcp.server.extension import Extension, MethodBinding
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from hollow.core.skills import SKILL_FILE, split_frontmatter
from hollow_demo.tickets.auth import AuthError, Settings, Verifier

EXTENSION_ID = "io.modelcontextprotocol/skills"
SCHEME = "skill://"
_SKIP = frozenset({".git", "__pycache__", "node_modules"})
INVALID_PARAMS = -32602


class SkillDirectory:
    """The skills under `root`, scanned fresh on every call (so edits publish immediately)."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _files(self, skill_dir: Path) -> dict[str, bytes]:
        out: dict[str, bytes] = {}
        stack = [skill_dir]
        while stack:
            for p in sorted(stack.pop().iterdir()):
                if p.name in _SKIP or p.name.startswith("."):
                    continue
                if p.is_symlink():
                    continue
                if p.is_dir():
                    stack.append(p)
                elif p.is_file():
                    out[p.relative_to(skill_dir).as_posix()] = p.read_bytes()
        return out

    def entries(self) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        out = []
        for d in sorted(self.root.iterdir()):
            if d.is_dir() and not d.name.startswith(".") and (d / SKILL_FILE).is_file():
                e = self._entry(d)
                if e is not None:
                    out.append(e)
        return out

    def _entry(self, d: Path) -> dict[str, Any] | None:
        files = self._files(d)
        try:
            front, _ = split_frontmatter(files[SKILL_FILE].decode("utf-8"))
            frontmatter = yaml.safe_load(front)
        except (ValueError, UnicodeDecodeError, yaml.YAMLError):
            return None
        if not isinstance(frontmatter, dict) or frontmatter.get("name") != d.name:
            return None  # SEP: the last path segment IS the skill name
        return {
            "uri": f"{SCHEME}{d.name}/{SKILL_FILE}",
            "frontmatter": frontmatter,
            "resources": [
                {
                    "uri": f"{SCHEME}{d.name}/{rel}",
                    "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                    "size": len(data),
                }
                for rel, data in sorted(files.items())
            ],
        }

    def entry(self, uri: str) -> dict[str, Any] | None:
        return next((e for e in self.entries() if e["uri"] == uri), None)

    def read(self, uri: str) -> bytes | None:
        """Bytes of `skill://<skill>/<rel>`; None if it is not a file of a served skill."""
        if not uri.startswith(SCHEME):
            return None
        name, _, rel = uri[len(SCHEME) :].partition("/")
        if not rel or ".." in rel.split("/") or "\\" in rel or name.startswith("."):
            return None
        d = self.root / name
        if not (d / SKILL_FILE).is_file() or self.entry(f"{SCHEME}{name}/{SKILL_FILE}") is None:
            return None
        return self._files(d).get(rel)


def _mime(rel: str) -> str:
    return "text/markdown" if rel.endswith(".md") else "text/plain"


class SkillsExtension(Extension):
    """`skills/list` and `skills/get` (the resource half is plain `resources/*`)."""

    identifier = EXTENSION_ID

    def __init__(self, directory: SkillDirectory):
        self.directory = directory

    def settings(self) -> dict[str, Any]:
        return {"directoryRead": False}

    def methods(self) -> list[MethodBinding]:
        return [
            MethodBinding("skills/list", types.PaginatedRequestParams, self._list),
            MethodBinding("skills/get", _GetParams, self._get),
        ]

    async def _list(self, ctx: Any, params: Any) -> dict[str, Any]:
        return {"resultType": "complete", "skills": self.directory.entries()}

    async def _get(self, ctx: Any, params: Any) -> dict[str, Any]:
        entry = self.directory.entry(params.uri)
        if entry is None:
            from mcp.shared.exceptions import MCPError

            raise MCPError(INVALID_PARAMS, f"unknown skill {params.uri!r}")
        return {"resultType": "complete", "skill": entry}


class _GetParams(types.RequestParams):
    uri: str


def build_server(directory: SkillDirectory, *, advertise: bool = True) -> MCPServer:
    """`advertise=False` serves the same skills as plain resources WITHOUT the extension (to
    exercise clients' fallback)."""
    mcp = MCPServer(
        "skills",
        instructions="Demo skills server (SEP-2640). Skills live under skill://<name>/SKILL.md.",
        extensions=[SkillsExtension(directory)] if advertise else None,
    )
    low = mcp._lowlevel_server  # replace the static resource handlers with dynamic ones

    async def list_resources(ctx: Any, params: Any) -> types.ListResourcesResult:
        res = [
            types.Resource(
                uri=r["uri"], name=r["uri"].rpartition("/")[2], mime_type=_mime(r["uri"])
            )
            for e in directory.entries()
            for r in e["resources"]
        ]
        return types.ListResourcesResult(resources=res)

    async def read_resource(ctx: Any, params: Any) -> types.ReadResourceResult:
        data = directory.read(str(params.uri))
        if data is None:
            from mcp.shared.exceptions import MCPError

            raise MCPError(INVALID_PARAMS, f"unknown resource {params.uri!r}")
        uri, mime = str(params.uri), _mime(str(params.uri))
        try:
            content: Any = types.TextResourceContents(
                uri=uri, mime_type=mime, text=data.decode("utf-8")
            )
        except UnicodeDecodeError:
            content = types.BlobResourceContents(
                uri=uri, mime_type="application/octet-stream", blob=base64.b64encode(data).decode()
            )
        return types.ReadResourceResult(contents=[content])

    low.add_request_handler("resources/list", types.PaginatedRequestParams, list_resources)
    low.add_request_handler("resources/read", types.ReadResourceRequestParams, read_resource)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    return mcp


class _McpAuth:
    def __init__(self, app: ASGIApp, verifier: Verifier, path: str = "/mcp"):
        self.app, self.verifier, self.path = app, verifier, path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].rstrip("/") == self.path:
            try:
                await self.verifier.identity(Request(scope).headers)
            except AuthError as e:
                await JSONResponse(
                    {"error": str(e)},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
                )(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_app(
    directory: str | Path | None = None,
    *,
    verifier: Verifier | None = None,
    auth: str | None = None,
    advertise: bool = True,
) -> ASGIApp:
    env = os.environ
    directory = directory or env.get("SKILLS_DIR", "demo/remote-skills")
    auth = auth or env.get("SKILLS_AUTH", "jwt")
    inner = build_server(SkillDirectory(directory), advertise=advertise).streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    if auth == "none":
        return inner
    if verifier is None:
        verifier = Verifier(
            Settings(
                issuer=env.get("HOLLOW_OIDC_ISSUER", Settings().issuer),
                audience=env.get("SKILLS_AUDIENCE", "skills-mcp"),
                jwks_url=env.get("HOLLOW_OIDC_JWKS_URL") or None,
            )
        )
    return _McpAuth(inner, verifier)


def main() -> None:
    env = os.environ
    uvicorn.run(
        create_app(),
        host=env.get("SKILLS_HOST", "127.0.0.1"),
        port=int(env.get("SKILLS_PORT", "8301")),
        log_level=env.get("SKILLS_LOG_LEVEL", "info"),
    )


if __name__ == "__main__":
    main()
