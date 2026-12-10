"""Client side of SEP-2640, the MCP skills extension (https://modelcontextprotocol.io/seps/2640).

Skills are resources `skill://<skill-path>/<file>`; `skills/list` and `skills/get` return entries
`{uri, frontmatter, resources: [{uri, digest, size}] | "dynamic"}`; the server declares
`capabilities.extensions["io.modelcontextprotocol/skills"]`. `mcp` 2.3 has no helpers, so the two
methods go through `ClientSession.send_request` with small request models.

Implemented: capability negotiation, `skills/list` (paginated), `skills/get`, `resources/read`
(text and blob), the manifest checks (complete, `SKILL.md` present, every URI under the skill
root, name == last path segment, 512 files / 16 MiB limits), per-file size and sha256
verification, and the frontmatter cross-check. `"dynamic"` skills are refused (no content
integrity, so an approval cannot pin them). Fallback for servers without the extension:
`resources/list` filtered to `skill://.../SKILL.md` plus sibling resources, with digests computed
locally (trust on first fetch; flagged `verified=False`). Not implemented:
`resources/directory/read`
(everything needed is in the manifest), `ttlMs`/`cacheScope` hints (hollow has its own refresh
interval), nested-skill activation consent (hollow loads top-level entries only).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import mcp_types as types
import yaml
from mcp.client.client import Client
from pydantic import Field, TypeAdapter

from hollow.core.skills import SKILL_FILE, split_frontmatter
from hollow.sources.base import SkillSourceError, check_relpath

EXTENSION_ID = "io.modelcontextprotocol/skills"
SCHEME = "skill://"
MAX_RESOURCES = 512  # SEP "Limits": resources per skill
MAX_TOTAL_BYTES = 16 * 1024 * 1024  # SEP "Limits": total size per skill
MAX_PAGES = 50
_DIGEST = re.compile(r"sha256:([0-9a-f]{64})")

_RAW = TypeAdapter(dict[str, Any])


class SkillsListParams(types.PaginatedRequestParams):
    pass


class SkillsGetParams(types.RequestParams):
    uri: str


class SkillsListRequest(types.Request[SkillsListParams, Literal["skills/list"]]):
    method: Literal["skills/list"] = "skills/list"
    params: SkillsListParams = Field(default_factory=SkillsListParams)


class SkillsGetRequest(types.Request[SkillsGetParams, Literal["skills/get"]]):
    method: Literal["skills/get"] = "skills/get"
    params: SkillsGetParams


class SkillProtocolError(SkillSourceError):
    """The server's skill entry violates SEP-2640 (so it is not loaded)."""


class SkillVerificationError(SkillSourceError):
    """Content did not match its manifest (size, sha256 or frontmatter). Fail closed."""


@dataclass(frozen=True)
class RemoteFile:
    uri: str
    rel: str  # path relative to the skill root
    digest: str | None  # lowercase hex sha256; None only in fallback mode
    size: int | None


@dataclass(frozen=True)
class RemoteSkill:
    uri: str  # skill://<skill-path>/SKILL.md
    skill_path: str  # "<skill-path>"; its last segment is the skill name
    name: str
    frontmatter: dict[str, Any] | None  # None only in fallback mode (read from SKILL.md)
    files: tuple[RemoteFile, ...]
    verified: bool = True  # False: no server-supplied digests (fallback)

    @property
    def listing_key(self) -> tuple[Any, ...]:
        """Changes iff the manifest changed; equal keys mean there is nothing new to fetch."""
        return (self.uri, tuple((f.rel, f.digest, f.size) for f in self.files))


def skill_path_of(uri: str) -> str | None:
    """`skill://a/b/SKILL.md` -> `a/b`; None if `uri` is not a skill's SKILL.md."""
    if not uri.startswith(SCHEME) or not uri.endswith("/" + SKILL_FILE):
        return None
    path = uri[len(SCHEME) : -len(SKILL_FILE) - 1]
    if not path or any(part in ("", ".", "..") for part in path.split("/")) or "\\" in path:
        return None
    return path


def parse_entry(raw: Any) -> RemoteSkill:
    """Validate one `skills/list` / `skills/get` entry. Raises SkillProtocolError."""
    if not isinstance(raw, dict):
        raise SkillProtocolError("skill entry is not an object")
    uri, fm, res = raw.get("uri"), raw.get("frontmatter"), raw.get("resources")
    if not isinstance(uri, str):
        raise SkillProtocolError("skill entry has no uri")
    path = skill_path_of(uri)
    if path is None:
        raise SkillProtocolError(f"{uri!r} is not a skill://<skill-path>/SKILL.md URI")
    if not isinstance(fm, dict) or not isinstance(fm.get("name"), str):
        raise SkillProtocolError(f"{uri}: frontmatter with a name is required")
    name = path.rsplit("/", 1)[-1]
    if fm["name"] != name:
        raise SkillProtocolError(
            f"{uri}: frontmatter name {fm['name']!r} does not match the last path segment"
        )
    if res == "dynamic":
        raise SkillProtocolError(f"{uri}: dynamic skills have no content integrity; not loaded")
    if not isinstance(res, list):
        raise SkillProtocolError(f"{uri}: resources must be an array (or 'dynamic')")
    if len(res) > MAX_RESOURCES:
        raise SkillProtocolError(f"{uri}: {len(res)} resources exceeds the limit {MAX_RESOURCES}")
    prefix = f"{SCHEME}{path}/"
    files: list[RemoteFile] = []
    seen: set[str] = set()
    total = 0
    for r in res:
        if not isinstance(r, dict) or not isinstance(r.get("uri"), str):
            raise SkillProtocolError(f"{uri}: malformed resource entry")
        ruri = r["uri"]
        if not ruri.startswith(prefix):
            raise SkillProtocolError(f"{uri}: resource {ruri!r} is outside the skill")
        rel = ruri[len(prefix) :]
        try:
            check_relpath(rel)
        except SkillSourceError as e:
            raise SkillProtocolError(f"{uri}: {e}") from e
        m = _DIGEST.fullmatch(str(r.get("digest")))
        size = r.get("size")
        if m is None:
            raise SkillProtocolError(f"{ruri}: digest must be sha256:<64 lowercase hex>")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise SkillProtocolError(f"{ruri}: size is required")
        if rel in seen:
            raise SkillProtocolError(f"{uri}: duplicate resource {rel!r}")
        seen.add(rel)
        total += size
        files.append(RemoteFile(ruri, rel, m.group(1), size))
    if SKILL_FILE not in seen:
        raise SkillProtocolError(f"{uri}: resources must include SKILL.md")
    if total > MAX_TOTAL_BYTES:
        raise SkillProtocolError(f"{uri}: {total} bytes exceeds the {MAX_TOTAL_BYTES} limit")
    return RemoteSkill(uri, path, name, dict(fm), tuple(sorted(files, key=lambda f: f.rel)))


class SkillsClient:
    """SEP-2640 operations over a connected `mcp.client.Client`."""

    def __init__(self, client: Client):
        self.client = client

    @property
    def has_extension(self) -> bool:
        ext = self.client.server_capabilities.extensions or {}
        return EXTENSION_ID in ext

    async def list_entries(self) -> list[RemoteSkill]:
        """Every valid skill the server enumerates. An invalid entry is skipped (and logged by
        the caller via `rejected`), never fatal for the rest of the listing."""
        entries, _ = await self.list_entries_with_errors()
        return entries

    async def list_entries_with_errors(self) -> tuple[list[RemoteSkill], list[str]]:
        if not self.has_extension:
            return await self._fallback_list(), []
        out: list[RemoteSkill] = []
        errors: list[str] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            res = await self.client.session.send_request(
                SkillsListRequest(params=SkillsListParams(cursor=cursor)), _RAW
            )
            for raw in res.get("skills") or []:
                try:
                    out.append(parse_entry(raw))
                except SkillProtocolError as e:
                    errors.append(str(e))
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return out, errors

    async def get_entry(self, uri: str) -> RemoteSkill:
        """`skills/get` (a skill absent from a partial listing is still retrievable)."""
        if not self.has_extension:
            for e in await self._fallback_list():
                if e.uri == uri:
                    return e
            raise SkillProtocolError(f"{uri}: server does not serve this skill")
        res = await self.client.session.send_request(
            SkillsGetRequest(params=SkillsGetParams(uri=uri)), _RAW
        )
        return parse_entry(res.get("skill"))

    async def read(self, uri: str) -> bytes:
        res = await self.client.read_resource(uri)
        if not res.contents:
            raise SkillVerificationError(f"{uri}: empty read")
        c = res.contents[0]
        if isinstance(c, types.TextResourceContents):
            return c.text.encode("utf-8")
        return base64.b64decode(c.blob, validate=True)

    async def fetch_files(self, entry: RemoteSkill) -> dict[str, bytes]:
        """Read every file of the entry and verify it. Raises SkillVerificationError on any
        size, sha256 or frontmatter mismatch (nothing is returned for a partly bad skill)."""
        files: dict[str, bytes] = {}
        for f in entry.files:
            data = await self.read(f.uri)
            if f.size is not None and len(data) != f.size:
                raise SkillVerificationError(
                    f"{f.uri}: size {len(data)} does not match the manifest ({f.size})"
                )
            if f.digest is not None and hashlib.sha256(data).hexdigest() != f.digest:
                raise SkillVerificationError(f"{f.uri}: sha256 does not match the manifest")
            files[f.rel] = data
        if entry.frontmatter is not None:
            check_frontmatter(entry, files[SKILL_FILE])
        return files

    # -- fallback: no extension -> resources/list filtered to skill:// ---------------------

    async def _fallback_list(self) -> list[RemoteSkill]:
        uris: list[str] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            res = await self.client.list_resources(cursor=cursor)
            uris += [str(r.uri) for r in res.resources if str(r.uri).startswith(SCHEME)]
            cursor = res.next_cursor
            if not cursor:
                break
        out: list[RemoteSkill] = []
        for uri in sorted(uris):
            path = skill_path_of(uri)
            if path is None:
                continue
            prefix = f"{SCHEME}{path}/"
            files = tuple(
                RemoteFile(u, u[len(prefix) :], None, None)
                for u in sorted(set(uris))
                if u.startswith(prefix) and _safe_rel(u[len(prefix) :])
            )
            if 0 < len(files) <= MAX_RESOURCES:
                out.append(RemoteSkill(uri, path, path.rsplit("/", 1)[-1], None, files, False))
        return out


def _safe_rel(rel: str) -> bool:
    try:
        check_relpath(rel)
    except SkillSourceError:
        return False
    return True


def _norm(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str, sort_keys=True))


def check_frontmatter(entry: RemoteSkill, skill_md: bytes) -> None:
    """SEP: the fetched SKILL.md's frontmatter must equal the entry's, field by field."""
    try:
        yaml_text, _ = split_frontmatter(skill_md.decode("utf-8"))
        actual = yaml.safe_load(yaml_text)
    except (ValueError, UnicodeDecodeError, yaml.YAMLError) as e:
        raise SkillVerificationError(f"{entry.uri}: SKILL.md frontmatter is unreadable: {e}") from e
    if not isinstance(actual, dict) or _norm(actual) != _norm(entry.frontmatter):
        raise SkillVerificationError(f"{entry.uri}: SKILL.md frontmatter differs from the listing")


def names_unique(entries: Sequence[RemoteSkill]) -> list[RemoteSkill]:
    """First entry wins per skill name (SEP: names are labels, not identifiers; hollow's
    skills are keyed by name, so a duplicate cannot be offered)."""
    seen: dict[str, RemoteSkill] = {}
    for e in entries:
        seen.setdefault(e.name, e)
    return list(seen.values())
