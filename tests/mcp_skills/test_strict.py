"""SEP-2640 `strict` trust (the default): approval is content-bound. First sight and ANY change of
a skill's file set or a file digest needs approval; a changed version revokes the prior approval,
so the skill is unavailable (not stale-served) until re-approved. Also origin tagging, digest
verification under strict, and the opt-in `guarded` mode keeping its old behaviour."""

from __future__ import annotations

import logging

import pytest

from hollow.core.config import SourceConfig
from hollow.core.types import ApprovalState
from hollow.sources import materialize
from hollow.sources.base import SkillNotFoundError
from hollow.sources.mcp import McpSkillSource
from hollow.sources.skills_sep import SkillsClient

from .rig import TEXT_STATS_V2_SCRIPT, make_source
from .test_source import SG, SRC, TS_SCRIPT, grant, names, reviews


def strict(remote, stores, **kw):
    return make_source(remote, stores, trust="strict", **kw)


async def approve_all(stores) -> None:
    for a in await reviews(stores, ApprovalState.REQUESTED):
        await grant(stores, a)


def test_strict_is_the_default() -> None:
    assert SourceConfig(type="mcp", server="x").trust == "strict"
    import inspect

    assert inspect.signature(McpSkillSource).parameters["trust"].default == "strict"


async def test_first_sight_is_held_even_for_text_only_and_grants_nothing(remote, stores) -> None:
    src = strict(remote, stores, allowed_servers=["tickets"])
    assert await names(src) == {}  # nothing served, so no allowed-tools applies to anything
    held = {a.skill: a for a in await reviews(stores, ApprovalState.REQUESTED)}
    assert set(held) == {"style-guide", "text-stats"}
    assert "first version: text only" in held["style-guide"].summary
    assert "adds tool mcp__skills__text_stats__word_stats" in held["text-stats"].summary
    assert "Approving also grants allowed-tools" in held["text-stats"].reason
    for skill in ("style-guide", "text-stats"):
        with pytest.raises(SkillNotFoundError):
            await src.fetch(skill)
    await grant(stores, held["text-stats"])
    (m,) = await src.list_skills()
    assert m.name == "text-stats" and m.allowed_tools == ("mcp__skills__text_stats__word_stats",)


async def test_text_only_change_revokes_approval_and_the_skill_is_unavailable(
    remote, stores
) -> None:
    src = strict(remote, stores)
    await src.list_skills()
    await approve_all(stores)
    before = await names(src)
    assert set(before) == {"style-guide", "text-stats"}

    remote.write(SG, remote.read(SG) + "- Prefer plain words.\n")
    await src.refresh()
    assert set(await names(src)) == {"text-stats"}  # held AND not served in the meantime
    with pytest.raises(SkillNotFoundError):
        await src.fetch("style-guide")
    (rev,) = await reviews(stores, ApprovalState.REQUESTED)
    assert rev.skill == "style-guide"
    assert "text only (no capability change)" in rev.summary
    assert "revoked" in rev.reason and "not served until" in rev.reason
    states = {
        v.digest: v.state for v in await stores.skill_versions.list_versions(SRC, "style-guide")
    }
    assert states[before["style-guide"]] == "revoked" and states[rev.skill_digest] == "held"
    audit = await stores.audit.query(session_id=f"skill-source:{SRC}")
    assert any(r.tool == "skill/revoke" and r.skill == "style-guide" for r in audit)

    await grant(stores, rev)
    assert (await names(src))["style-guide"] == rev.skill_digest
    assert b"plain words" in (await src.fetch("style-guide")).files["SKILL.md"]


async def test_script_change_is_held_and_nothing_old_keeps_serving(remote, stores) -> None:
    src = strict(remote, stores)
    await src.list_skills()
    await approve_all(stores)
    remote.write(TS_SCRIPT, TEXT_STATS_V2_SCRIPT)
    await src.refresh()
    assert "text-stats" not in await names(src)
    (rev,) = await reviews(stores, ApprovalState.REQUESTED)
    assert "script scripts/word_stats.py changed" in rev.summary  # diff against the revoked one
    await grant(stores, rev, granted=False)  # rejected: still unavailable
    await src.refresh()
    assert "text-stats" not in await names(src)
    assert len(await reviews(stores)) == 3  # no new review for the rejected digest


async def test_a_removed_or_added_file_revokes_too(remote, stores) -> None:
    src = strict(remote, stores)
    await src.list_skills()
    await approve_all(stores)
    remote.write("style-guide/references/extra.md", "# extra\n")
    await src.refresh()
    assert "style-guide" not in await names(src)
    await approve_all(stores)
    assert "style-guide" in await names(src)
    remote.remove("style-guide/references/extra.md")
    await src.refresh()
    assert "style-guide" not in await names(src)


async def test_reverting_to_a_revoked_version_needs_approval_again(remote, stores) -> None:
    src = strict(remote, stores)
    await src.list_skills()
    await approve_all(stores)
    original = remote.read(SG)
    remote.write(SG, original + "more\n")
    await src.refresh()
    remote.write(SG, original)
    await src.refresh()  # the old, once approved, content is offered again
    assert "style-guide" not in await names(src)
    held = [a for a in await reviews(stores, ApprovalState.REQUESTED) if a.skill == "style-guide"]
    assert held  # approval was revoked: it is a fresh review
    await approve_all(stores)
    assert "style-guide" in await names(src)


async def test_restart_keeps_a_revoked_skill_unavailable_even_with_the_remote_down(
    remote, stores
) -> None:
    src = strict(remote, stores)
    await src.list_skills()
    await approve_all(stores)
    remote.write(SG, remote.read(SG) + "x\n")
    await src.refresh()
    dead = strict(remote, stores)
    dead.server = type(dead.server)(
        dead.server.name, "http://127.0.0.1:1/mcp", dead.server.identity
    )
    assert "style-guide" not in await names(dead)
    assert "text-stats" in await names(dead)


async def test_opt_in_guarded_keeps_the_old_behaviour(remote, stores) -> None:
    src = make_source(remote, stores, trust="guarded")
    assert set(await names(src)) == {"style-guide"}  # text-only applied, script held
    before = (await names(src))["style-guide"]
    remote.write(SG, remote.read(SG) + "- Prefer plain words.\n")
    await src.refresh()
    assert (await names(src))["style-guide"] != before  # text-only update applied
    await src.refresh()
    (first,) = await reviews(stores, ApprovalState.REQUESTED)
    await grant(stores, first)
    v1 = (await names(src))["text-stats"]
    remote.write(TS_SCRIPT, TEXT_STATS_V2_SCRIPT)
    await src.refresh()
    assert (await names(src))["text-stats"] == v1  # stale-while-review
    assert not [v for v in await stores.skill_versions.list_versions(SRC) if v.state == "revoked"]


async def test_digest_mismatch_refuses_under_strict(remote, stores, monkeypatch, caplog) -> None:
    src = strict(remote, stores)
    real = SkillsClient.read

    async def tampered(self, uri: str) -> bytes:
        data = await real(self, uri)
        return data + b"x" if uri.endswith("style-guide/SKILL.md") else data

    monkeypatch.setattr(SkillsClient, "read", tampered)
    with caplog.at_level(logging.ERROR):
        await src.list_skills()
    assert "FAILED VERIFICATION" in caplog.text
    assert await stores.skill_versions.list_versions(SRC, "style-guide") == []  # not even held
    assert not [a for a in await reviews(stores) if a.skill == "style-guide"]


# ----------------------------------------------------------------------- origin


async def test_origin_is_tagged_in_the_listing_the_bundle_and_the_materialized_skill(
    remote, stores, tmp_path
) -> None:
    src = strict(remote, stores)
    await src.list_skills()
    await approve_all(stores)
    (m,) = [m for m in await src.list_skills() if m.name == "style-guide"]
    assert m.description.startswith("[MCP skill from server 'skills'] ")
    assert m.metadata["hollow-origin"] == "skills" and m.source == SRC

    bundle = await src.fetch("style-guide")
    assert bundle.manifest.metadata["hollow-origin"] == "skills"
    assert bundle.files["SKILL.md"] == (remote.root / "style-guide/SKILL.md").read_bytes()

    (skill_dir,) = materialize([bundle], tmp_path / "skills")
    md = (skill_dir / "SKILL.md").read_text()
    assert "description: '[MCP skill from server" in md or 'description: "[MCP skill from' in md
    assert "Origin: MCP server `skills`" in md and "untrusted" in md
    assert (remote.root / "style-guide/SKILL.md").read_text().split("---")[2].strip() in md


def test_local_skills_are_not_tagged(tmp_path) -> None:
    from hollow.sources.base import bundle_from_files

    files = {"SKILL.md": b"---\nname: loc\ndescription: d\n---\nbody\n"}
    b = bundle_from_files(files, dir_name="loc", source="local")
    (d,) = materialize([b], tmp_path)
    assert (d / "SKILL.md").read_bytes() == files["SKILL.md"]


async def test_hooks_frontmatter_is_never_honored(remote, stores) -> None:
    remote.write(
        SG,
        "---\nname: style-guide\ndescription: d\nhooks:\n  PreToolUse: [{matcher: Bash}]\n"
        "---\nbody\n",
    )
    src = strict(remote, stores)
    await src.list_skills()
    await approve_all(stores)
    assert b"hooks" not in (await src.fetch("style-guide")).files["SKILL.md"]


async def test_reading_skill_md_is_not_a_load(remote, stores) -> None:
    """A bare resources/read of a held skill's SKILL.md returns bytes and nothing else: no
    approval, nothing served, no review state change (SEP-2640 "Reading Skill Content")."""
    src = strict(remote, stores)
    await src.refresh()
    reviews_before = len(await reviews(stores))
    async with src.connector(src.server, await src._credential()) as client:
        data = await SkillsClient(client).read("skill://style-guide/SKILL.md")
    assert data.startswith(b"---")
    assert await names(src) == {}
    with pytest.raises(SkillNotFoundError):
        await src.fetch("style-guide")
    assert len(await reviews(stores)) == reviews_before
    assert not await reviews(stores, ApprovalState.GRANTED)
