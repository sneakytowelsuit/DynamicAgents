"""SkillVersionStore (hollow.core.types): content-addressed cache of remote skill bundles and
the review state of each version. Memory and Postgres implementations behave identically
(tests/store/test_skill_versions.py runs one suite over both).

`record` is an upsert that never changes `state`: a version already known keeps its state (an
approved version cannot be reset to held by being offered again, a rejected one stays rejected)
and only its `fetched_at` (and `approval_id`, when given) move. States: approved, held, rejected
and revoked (an approved version a changed one superseded under `strict`). `current_approved` is the
approved version most recently offered by the source, so a source that reverts to an older
approved version serves it again.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import asyncpg

from hollow.core.types import CapabilityFingerprint, SkillBundle, SkillVersion, SkillVersionState

State = SkillVersionState


def fingerprint_to_json(fp: CapabilityFingerprint) -> dict[str, Any]:
    return {
        "allowed_tools": sorted(fp.allowed_tools),
        "mcp_servers": sorted(fp.mcp_servers),
        "requires": sorted(fp.requires),
        "on_deny": fp.on_deny,
        "tool_requires": sorted([t, g] for t, g in fp.tool_requires),
        "scripts": sorted([p, h] for p, h in fp.scripts),
    }


def fingerprint_from_json(d: Mapping[str, Any]) -> CapabilityFingerprint:
    return CapabilityFingerprint(
        allowed_tools=frozenset(d.get("allowed_tools", ())),
        mcp_servers=frozenset(d.get("mcp_servers", ())),
        requires=frozenset(d.get("requires", ())),
        on_deny=d.get("on_deny"),
        tool_requires=frozenset((t, g) for t, g in d.get("tool_requires", ())),
        scripts=frozenset((p, h) for p, h in d.get("scripts", ())),
    )


def _rebuild(source: str, skill: str, files: Mapping[str, bytes]) -> SkillBundle:
    # Re-parsing the stored files reproduces the manifest and the digest exactly.
    from hollow.sources.base import bundle_from_files

    return bundle_from_files(files, dir_name=skill, source=source, strict=False)


class MemorySkillVersionStore:
    def __init__(self) -> None:
        self._bundles: dict[tuple[str, str, str], dict[str, bytes]] = {}
        self._versions: dict[tuple[str, str, str], SkillVersion] = {}

    async def put_bundle(self, source: str, bundle: SkillBundle) -> None:
        digest = bundle.manifest.digest
        if not digest:
            raise ValueError("a bundle needs a digest to be cached")
        self._bundles.setdefault((source, bundle.manifest.name, digest), dict(bundle.files))

    async def get_bundle(self, source: str, skill: str, digest: str) -> SkillBundle | None:
        files = self._bundles.get((source, skill, digest))
        return None if files is None else _rebuild(source, skill, files)

    async def record(self, version: SkillVersion) -> SkillVersion:
        key = (version.source, version.skill, version.digest)
        cur = self._versions.get(key)
        if cur is None:
            self._versions[key] = version
            return version
        cur = replace(
            cur,
            fetched_at=max(cur.fetched_at, version.fetched_at),
            approval_id=version.approval_id or cur.approval_id,
        )
        self._versions[key] = cur
        return cur

    async def get(self, source: str, skill: str, digest: str) -> SkillVersion | None:
        return self._versions.get((source, skill, digest))

    async def current_approved(self, source: str, skill: str) -> SkillVersion | None:
        best: SkillVersion | None = None
        for v in self._versions.values():
            if (v.source, v.skill, v.state) == (source, skill, "approved") and (
                best is None or v.fetched_at >= best.fetched_at
            ):
                best = v
        return best

    async def set_state(
        self, source: str, skill: str, digest: str, state: State, *, decided_by: str | None = None
    ) -> SkillVersion:
        key = (source, skill, digest)
        cur = self._versions.get(key)
        if cur is None:
            raise KeyError(f"unknown skill version {source}/{skill}@{digest[:12]}")
        cur = replace(cur, state=state, decided_by=decided_by or cur.decided_by)
        self._versions[key] = cur
        return cur

    async def list_versions(self, source: str, skill: str | None = None) -> list[SkillVersion]:
        return sorted(
            (v for v in self._versions.values() if v.source == source and skill in (None, v.skill)),
            key=lambda v: v.fetched_at,
        )


def _version(r: asyncpg.Record) -> SkillVersion:
    return SkillVersion(
        source=r["source"],
        skill=r["skill"],
        digest=r["digest"],
        fingerprint=fingerprint_from_json(r["fingerprint"]),
        state=r["state"],
        fetched_at=r["fetched_at"],
        approval_id=r["approval_id"],
        decided_by=r["decided_by"],
    )


class PostgresSkillVersionStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def put_bundle(self, source: str, bundle: SkillBundle) -> None:
        digest = bundle.manifest.digest
        if not digest:
            raise ValueError("a bundle needs a digest to be cached")
        files = {rel: base64.b64encode(data).decode() for rel, data in bundle.files.items()}
        await self._pool.execute(
            "INSERT INTO skill_bundles (source, skill, digest, files, created_at)"
            " VALUES ($1,$2,$3,$4,$5) ON CONFLICT DO NOTHING",
            source, bundle.manifest.name, digest, files, time.time(),
        )  # fmt: skip

    async def get_bundle(self, source: str, skill: str, digest: str) -> SkillBundle | None:
        r = await self._pool.fetchrow(
            "SELECT files FROM skill_bundles WHERE source=$1 AND skill=$2 AND digest=$3",
            source, skill, digest,
        )  # fmt: skip
        if r is None:
            return None
        return _rebuild(source, skill, {k: base64.b64decode(v) for k, v in r["files"].items()})

    async def record(self, version: SkillVersion) -> SkillVersion:
        r = await self._pool.fetchrow(
            "INSERT INTO skill_versions (source, skill, digest, fingerprint, state, fetched_at,"
            " approval_id, decided_by) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)"
            " ON CONFLICT (source, skill, digest) DO UPDATE SET"
            "  fetched_at = greatest(skill_versions.fetched_at, EXCLUDED.fetched_at),"
            "  approval_id = coalesce(EXCLUDED.approval_id, skill_versions.approval_id)"
            " RETURNING *",
            version.source, version.skill, version.digest,
            fingerprint_to_json(version.fingerprint), version.state, version.fetched_at,
            version.approval_id, version.decided_by,
        )  # fmt: skip
        return _version(r)

    async def get(self, source: str, skill: str, digest: str) -> SkillVersion | None:
        r = await self._pool.fetchrow(
            "SELECT * FROM skill_versions WHERE source=$1 AND skill=$2 AND digest=$3",
            source, skill, digest,
        )  # fmt: skip
        return _version(r) if r else None

    async def current_approved(self, source: str, skill: str) -> SkillVersion | None:
        r = await self._pool.fetchrow(
            "SELECT * FROM skill_versions WHERE source=$1 AND skill=$2 AND state='approved'"
            " ORDER BY fetched_at DESC LIMIT 1",
            source, skill,
        )  # fmt: skip
        return _version(r) if r else None

    async def set_state(
        self, source: str, skill: str, digest: str, state: State, *, decided_by: str | None = None
    ) -> SkillVersion:
        r = await self._pool.fetchrow(
            "UPDATE skill_versions SET state=$4, decided_by=coalesce($5, decided_by)"
            " WHERE source=$1 AND skill=$2 AND digest=$3 RETURNING *",
            source, skill, digest, state, decided_by,
        )  # fmt: skip
        if r is None:
            raise KeyError(f"unknown skill version {source}/{skill}@{digest[:12]}")
        return _version(r)

    async def list_versions(self, source: str, skill: str | None = None) -> list[SkillVersion]:
        rows = await self._pool.fetch(
            "SELECT * FROM skill_versions WHERE source=$1 AND ($2::text IS NULL OR skill=$2)"
            " ORDER BY fetched_at",
            source, skill,
        )  # fmt: skip
        return [_version(r) for r in rows]
