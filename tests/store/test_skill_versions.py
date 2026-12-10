"""SkillVersionStore conformance (docs/wave4.md section 2) over both backends, plus the
McpSkillSource review flow on whichever backend the fixture picked."""

from __future__ import annotations

import pytest

from hollow.core.types import (
    ApprovalState,
    CapabilityFingerprint,
    Principal,
    RoleHierarchy,
    SkillVersion,
)
from hollow.host.stores import decide_and_enqueue
from hollow.sources.base import bundle_from_files
from hollow.store import Stores

pytestmark = pytest.mark.asyncio

FILES = {
    "SKILL.md": b"---\nname: demo\ndescription: A demo.\n---\nbody\n",
    "scripts/run.py": b"#!/usr/bin/env python\nprint(1)\x00\xff",  # binary-safe
}
FP = CapabilityFingerprint(
    allowed_tools=frozenset({"mcp__a__b"}),
    mcp_servers=frozenset({"a"}),
    requires=frozenset({"g"}),
    on_deny="ask",
    tool_requires=frozenset({("mcp__a__b", "g2")}),
    scripts=frozenset({("scripts/run.py", "ab" * 32)}),
)


def version(digest="d1", state="held", at=1.0, **kw) -> SkillVersion:
    return SkillVersion("src", "demo", digest, FP, state, at, **kw)


async def test_bundles_are_content_addressed_and_round_trip(stores: Stores) -> None:
    b = bundle_from_files(FILES, dir_name="demo", source="src")
    await stores.skill_versions.put_bundle("src", b)
    await stores.skill_versions.put_bundle("src", b)  # idempotent
    got = await stores.skill_versions.get_bundle("src", "demo", b.manifest.digest)
    assert got is not None and got.files == FILES and got.manifest == b.manifest
    assert await stores.skill_versions.get_bundle("src", "demo", "nope") is None
    assert await stores.skill_versions.get_bundle("other", "demo", b.manifest.digest) is None


async def test_record_round_trips_the_fingerprint_and_never_resets_state(stores: Stores) -> None:
    v = stores.skill_versions
    rec = await v.record(version(approval_id="ap1"))
    assert rec.fingerprint == FP and rec.state == "held" and rec.approval_id == "ap1"
    await v.set_state("src", "demo", "d1", "approved", decided_by="root")
    again = await v.record(version(state="held", at=5.0))  # offered again as "held"
    assert again.state == "approved" and again.fetched_at == 5.0 and again.approval_id == "ap1"
    assert again.decided_by == "root"
    got = await v.get("src", "demo", "d1")
    assert got == again


async def test_current_approved_is_the_latest_offered_approved_version(stores: Stores) -> None:
    v = stores.skill_versions
    assert await v.current_approved("src", "demo") is None
    await v.record(version("d1", "approved", at=1.0))
    await v.record(version("d2", "approved", at=2.0))
    await v.record(version("d3", "held", at=3.0))
    await v.record(version("d4", "rejected", at=4.0))
    assert (await v.current_approved("src", "demo")).digest == "d2"
    await v.record(version("d1", "approved", at=9.0))  # the remote went back to d1
    assert (await v.current_approved("src", "demo")).digest == "d1"
    await v.set_state("src", "demo", "d3", "approved")
    assert (await v.current_approved("src", "demo")).digest == "d1"  # d3 last offered at 3.0
    assert await v.current_approved("src", "other") is None
    assert await v.current_approved("elsewhere", "demo") is None


async def test_set_state_and_list_versions(stores: Stores) -> None:
    v = stores.skill_versions
    await v.record(version("d2", at=2.0))
    await v.record(version("d1", at=1.0))
    await v.record(SkillVersion("src", "other", "x", FP, "approved", 3.0))
    await v.record(SkillVersion("src2", "demo", "y", FP, "approved", 3.0))
    assert [x.digest for x in await v.list_versions("src")] == ["d1", "d2", "x"]
    assert [x.digest for x in await v.list_versions("src", "demo")] == ["d1", "d2"]
    r = await v.set_state("src", "demo", "d2", "rejected", decided_by="alice")
    assert (r.state, r.decided_by) == ("rejected", "alice")
    with pytest.raises(KeyError):
        await v.set_state("src", "demo", "nope", "approved")


async def test_review_flow_over_this_backend(stores: Stores, tmp_path) -> None:
    from mcp_skills.rig import make_source, serve

    with serve(tmp_path) as remote:
        src = make_source(remote, stores)
        assert {m.name for m in await src.list_skills()} == {"style-guide"}
        (rev,) = await stores.approvals.list_pending()
        assert rev.kind == "skill_update" and rev.skill_digest
        done = await decide_and_enqueue(
            stores, rev.id, Principal("root", roles=frozenset({"admin"})), granted=True,
            hierarchy=RoleHierarchy(),
        )  # fmt: skip
        assert done.state is ApprovalState.GRANTED
        assert {m.name for m in await src.list_skills()} == {"style-guide", "text-stats"}
        assert (await src.fetch("text-stats")).manifest.digest == rev.skill_digest
        # a skill_update decision resumes no session: the outbox stays empty
        assert await stores.outbox.claim("resume", 10, 60.0) == []
        # a source rebuilt over the same stores (new process) serves the same approved digests
        again = make_source(remote, stores)
        assert {m.name: m.digest for m in await again.list_skills()}["text-stats"] == (
            rev.skill_digest
        )
