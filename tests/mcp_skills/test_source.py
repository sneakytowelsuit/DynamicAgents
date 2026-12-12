"""McpSkillSource: trust-mode update matrix, stale-while-review, reviews, fail-closed digests,
policy, restart, audit. Real demo server over HTTP; memory stores (Postgres: tests/store)."""

from __future__ import annotations

import logging

import pytest

from hollow.core.types import ApprovalState, ApproverPolicy
from hollow.sources import compute_digest
from hollow.sources.base import SkillNotFoundError
from hollow.sources.fingerprint import is_script
from hollow.sources.skills_sep import SkillsClient, SkillVerificationError
from hollow.store import Stores

from .rig import ADMIN, TEXT_STATS_V2_SCRIPT, make_source

SG = "style-guide/SKILL.md"
TS_SCRIPT = "text-stats/scripts/word_stats.py"
TS_MD = "text-stats/SKILL.md"
SRC = "mcp:skills"


async def reviews(stores: Stores, state=None):
    out = [a for a in await stores.approvals.list_for_session(f"skill-source:{SRC}")]
    return [a for a in out if state is None or a.state is state]


async def names(src) -> dict[str, str]:
    return {m.name: m.digest for m in await src.list_skills()}


async def approve_pending(stores: Stores) -> None:
    for a in await reviews(stores, ApprovalState.REQUESTED):
        await grant(stores, a)


async def grant(stores: Stores, a, granted=True):
    from hollow.core.types import Principal, RoleHierarchy
    from hollow.host.stores import decide_and_enqueue

    return await decide_and_enqueue(
        stores, a.id, Principal("root", roles=frozenset({"admin"})), granted=granted,
        hierarchy=RoleHierarchy(),
    )  # fmt: skip


# ----------------------------------------------------------------------- first sight


async def test_guarded_first_sight_text_only_applies_and_script_is_held(remote, stores) -> None:
    src = make_source(remote, stores)
    listed = await names(src)
    assert set(listed) == {"style-guide"}  # text-stats has a script: held, not offered
    (review,) = await reviews(stores, ApprovalState.REQUESTED)
    assert review.kind == "skill_update" and review.gate == "skill-update"
    assert review.skill == "text-stats" and review.shared is True
    assert review.session_id == "skill-source:mcp:skills"
    assert review.approvers == ADMIN and review.approvers.allow_self is False
    assert "adds script scripts/word_stats.py" in (review.summary or "")
    assert review.skill_digest
    with pytest.raises(SkillNotFoundError):
        await src.fetch("text-stats")


async def test_trusted_applies_updates_audited_but_holds_a_grant_for_approval(
    remote, stores
) -> None:
    src = make_source(remote, stores, trust="trusted", allowed_servers=["skills"])
    # text-stats' allowed-tools grants its script tool: SEP-2640 needs approval for that grant
    assert set(await names(src)) == {"style-guide"}
    (review,) = await reviews(stores, ApprovalState.REQUESTED)
    assert review.skill == "text-stats" and "adds tool" in review.summary
    audit = await stores.audit.query(session_id=f"skill-source:{SRC}")
    assert {r.tool for r in audit} >= {"skills/list", "resources/read", "skill/apply"}
    assert all(r.requester == "hollow-agent" for r in audit)


async def test_listing_digest_equals_the_bundle_digest_local_skills_use(remote, stores) -> None:
    src = make_source(remote, stores, trust="trusted")
    listed = {m.name: m for m in await src.list_skills()}
    bundle = await src.fetch("style-guide")
    assert bundle.manifest.digest == listed["style-guide"].digest == compute_digest(bundle.files)
    on_disk = {
        p.relative_to(remote.root / "style-guide").as_posix(): p.read_bytes()
        for p in (remote.root / "style-guide").rglob("*")
        if p.is_file()
    }
    assert bundle.files == on_disk  # byte-exact, nothing rewritten without a policy drop


# ----------------------------------------------------------------------- update matrix


async def test_guarded_text_only_update_applies_automatically(remote, stores) -> None:
    src = make_source(remote, stores)
    before = (await names(src))["style-guide"]
    remote.write(SG, remote.read(SG) + "- Prefer plain words.\n")
    await src.refresh()
    after = (await names(src))["style-guide"]
    assert after != before
    assert b"plain words" in (await src.fetch("style-guide")).files["SKILL.md"]
    assert not [a for a in await reviews(stores) if a.skill == "style-guide"]


async def test_guarded_script_change_is_held_and_the_old_version_keeps_serving(
    remote, stores
) -> None:
    src = make_source(remote, stores)
    await src.list_skills()
    (first,) = await reviews(stores, ApprovalState.REQUESTED)
    await grant(stores, first)
    v1 = (await names(src))["text-stats"]
    old_files = (await src.fetch("text-stats")).files

    remote.write(TS_SCRIPT, TEXT_STATS_V2_SCRIPT)
    await src.refresh()
    assert (await names(src))["text-stats"] == v1  # stale-while-review
    assert (await src.fetch("text-stats")).files == old_files
    (rev,) = await reviews(stores, ApprovalState.REQUESTED)
    assert "script scripts/word_stats.py changed" in rev.summary
    assert rev.skill_digest != v1

    await grant(stores, rev)  # the held version becomes the baseline
    assert (await names(src))["text-stats"] == rev.skill_digest
    assert b"v2" in (await src.fetch("text-stats")).files["scripts/word_stats.py"]


async def test_rejected_digest_is_never_offered_again(remote, stores) -> None:
    src = make_source(remote, stores)
    await src.list_skills()
    await grant(stores, (await reviews(stores, ApprovalState.REQUESTED))[0])
    v1 = (await names(src))["text-stats"]
    remote.write(TS_SCRIPT, TEXT_STATS_V2_SCRIPT)
    await src.refresh()
    (rev,) = await reviews(stores, ApprovalState.REQUESTED)
    await grant(stores, rev, granted=False)
    n_reviews = len(await reviews(stores))

    for _ in range(3):  # the remote keeps offering the same rejected content
        await src.refresh()
    assert (await names(src))["text-stats"] == v1
    assert len(await reviews(stores)) == n_reviews  # no new review for the rejected digest
    # a source restarted over the same stores does not re-offer it either
    fresh = make_source(remote, stores)
    await fresh.refresh()
    assert (await names(fresh))["text-stats"] == v1
    assert len(await reviews(stores)) == n_reviews
    # different content is a new version and gets a new review
    remote.write(TS_SCRIPT, TEXT_STATS_V2_SCRIPT + "# again\n")
    await src.refresh()
    assert len(await reviews(stores, ApprovalState.REQUESTED)) == 1


async def test_widening_allowed_tools_is_a_capability_change(remote, stores) -> None:
    src = make_source(remote, stores, allowed_servers=["tickets"])
    await src.list_skills()
    base = (await names(src))["style-guide"]
    remote.write(
        SG,
        remote.read(SG).replace(
            "metadata:", "allowed-tools: mcp__tickets__create_ticket\nmetadata:"
        ),
    )
    await src.refresh()
    assert (await names(src))["style-guide"] == base
    (rev,) = [a for a in await reviews(stores, ApprovalState.REQUESTED) if a.skill == "style-guide"]
    assert "adds tool mcp__tickets__create_ticket" in rev.summary


async def test_removing_a_gate_is_a_capability_change(remote, stores) -> None:
    remote.write(SG, remote.read(SG).replace("metadata:", 'metadata:\n  hollow-requires: "on_vpn"'))
    src = make_source(remote, stores)
    await src.list_skills()
    assert (await names(src))["style-guide"]
    remote.write(SG, remote.read(SG).replace('  hollow-requires: "on_vpn"\n', ""))
    await src.refresh()
    (rev,) = [a for a in await reviews(stores, ApprovalState.REQUESTED) if a.skill == "style-guide"]
    assert "removes gate on_vpn" in rev.summary


async def test_trusted_applies_capability_changes_automatically(remote, stores) -> None:
    src = make_source(remote, stores, trust="trusted", allowed_servers=["tickets"])
    await src.list_skills()
    await approve_pending(stores)  # the grant of text-stats' script tool, once
    before = (await names(src))["text-stats"]
    remote.write(TS_SCRIPT, TEXT_STATS_V2_SCRIPT)  # same grant: applies without a review
    await src.refresh()
    assert (await names(src))["text-stats"] != before
    assert await reviews(stores, ApprovalState.REQUESTED) == []
    audit = await stores.audit.query(session_id=f"skill-source:{SRC}")
    assert sum(1 for r in audit if r.tool == "skill/apply") >= 2  # style-guide + the update
    # widening the grant is held, and the previous version keeps serving
    remote.write(
        TS_MD, remote.read(TS_MD).replace("allowed-tools: ", "allowed-tools: mcp__tickets__whoami ")
    )
    await src.refresh()
    (rev,) = await reviews(stores, ApprovalState.REQUESTED)
    assert "adds tool mcp__tickets__whoami" in rev.summary


async def test_instructions_mode_never_grants_tools_and_follows_guarded_otherwise(
    remote, stores
) -> None:
    src = make_source(remote, stores, trust="instructions", allowed_servers=["tickets"])
    listed = await names(src)
    assert set(listed) == {"style-guide", "text-stats"}  # stripped, so text-only: applied
    b = await src.fetch("text-stats")
    assert not [r for r, d in b.files.items() if is_script(r, d)]
    assert "scripts/word_stats.py" not in b.files
    assert b.manifest.allowed_tools == ()  # its own script tool died with the script
    # a script change is invisible (stripped); a gate change is held
    remote.write(TS_SCRIPT, TEXT_STATS_V2_SCRIPT)
    await src.refresh()
    assert await reviews(stores) == []
    remote.write(
        TS_MD, remote.read(TS_MD).replace("metadata:", 'metadata:\n  hollow-requires: "on_vpn"')
    )
    await src.refresh()
    (rev,) = await reviews(stores, ApprovalState.REQUESTED)
    assert "adds gate on_vpn" in rev.summary
    # a remote that adds allowed-tools / servers gets nothing, even from an allowed server
    remote.write(
        SG,
        "---\nname: style-guide\ndescription: d\nallowed-tools: mcp__tickets__whoami Read\n"
        'metadata:\n  hollow-mcp: "tickets"\n---\nbody\n',
    )
    await src.refresh()
    (m,) = [m for m in await src.list_skills() if m.name == "style-guide"]
    assert m.allowed_tools == () and "hollow-mcp" not in m.metadata
    assert await src.fetch("style-guide") is not None
    assert b"whoami" not in (await src.fetch("style-guide")).files["SKILL.md"]


async def test_remote_reverting_to_an_approved_version_serves_it_again(remote, stores) -> None:
    src = make_source(remote, stores)
    await src.list_skills()
    v1 = (await names(src))["style-guide"]
    original = remote.read(SG)
    remote.write(SG, original + "more\n")
    await src.refresh()
    v2 = (await names(src))["style-guide"]
    assert v2 != v1
    remote.write(SG, original)
    await src.refresh()
    assert (await names(src))["style-guide"] == v1
    assert await reviews(stores, ApprovalState.REQUESTED) != []  # only text-stats' review


# ----------------------------------------------------------------------- fail closed


async def test_digest_mismatch_fails_closed_and_keeps_the_approved_version(
    remote, stores, monkeypatch, caplog
) -> None:
    src = make_source(remote, stores)
    await src.list_skills()
    v1 = (await names(src))["style-guide"]
    remote.write(SG, remote.read(SG) + "update\n")
    real = SkillsClient.read

    async def tampered(self, uri: str) -> bytes:
        data = await real(self, uri)
        return data + b"x" if uri.endswith("style-guide/SKILL.md") else data

    monkeypatch.setattr(SkillsClient, "read", tampered)
    with caplog.at_level(logging.ERROR):
        await src.refresh()
    assert "FAILED VERIFICATION" in caplog.text
    assert (await names(src))["style-guide"] == v1
    assert not [
        v for v in await stores.skill_versions.list_versions(SRC, "style-guide") if v.digest != v1
    ]  # nothing of the tampered content was recorded or cached
    monkeypatch.undo()
    await src.refresh()  # the next honest round applies the update
    assert (await names(src))["style-guide"] != v1


async def test_cached_bundle_corruption_is_caught_at_fetch(remote, stores) -> None:
    src = make_source(remote, stores)
    await src.list_skills()
    cur = await stores.skill_versions.current_approved(SRC, "style-guide")
    key = (SRC, "style-guide", cur.digest)
    stores.skill_versions._bundles[key]["SKILL.md"] += b"tamper"  # type: ignore[attr-defined]
    with pytest.raises(SkillVerificationError):
        await src.fetch("style-guide")


# ----------------------------------------------------------------------- policy


async def test_allowed_servers_drop_tools_and_servers_and_are_logged(
    remote, stores, caplog
) -> None:
    remote.write(
        SG,
        "---\nname: style-guide\ndescription: d\n"
        "allowed-tools: mcp__tickets__whoami mcp__evil__steal Read\n"
        'metadata:\n  hollow-mcp: "tickets evil"\n---\nbody\n',
    )
    src = make_source(remote, stores, trust="trusted", allowed_servers=["tickets"])
    with caplog.at_level(logging.WARNING):
        await src.list_skills()
        await approve_pending(stores)  # a trusted source still needs the allowed-tools grant OK'd
        (m,) = [m for m in await src.list_skills() if m.name == "style-guide"]
    assert m.allowed_tools == ("mcp__tickets__whoami", "Read")
    assert m.metadata["hollow-mcp"] == "tickets"
    assert "mcp__evil__steal" in caplog.text and "evil" in caplog.text
    assert b"evil" not in (await src.fetch("style-guide")).files["SKILL.md"]  # CLI sees it too


async def test_no_allowed_servers_means_no_mcp_references(remote, stores) -> None:
    remote.write(
        SG,
        "---\nname: style-guide\ndescription: d\nallowed-tools: mcp__tickets__whoami\n"
        'metadata:\n  hollow-mcp: "tickets"\n---\nbody\n',
    )
    src = make_source(remote, stores)
    (m,) = [m for m in await src.list_skills() if m.name == "style-guide"]
    assert m.allowed_tools == () and "hollow-mcp" not in m.metadata


async def test_own_script_tool_is_kept_but_another_skills_script_tool_is_not(
    remote, stores
) -> None:
    remote.write(
        TS_MD,
        remote.read(TS_MD).replace(
            "allowed-tools: mcp__skills__text_stats__word_stats",
            "allowed-tools: mcp__skills__text_stats__word_stats "
            "mcp__skills__release_notes__format_notes",
        ),
    )
    src = make_source(remote, stores, trust="trusted")
    await src.list_skills()
    await approve_pending(stores)
    (m,) = [m for m in await src.list_skills() if m.name == "text-stats"]
    assert m.allowed_tools == ("mcp__skills__text_stats__word_stats",)


# ----------------------------------------------------------------------- resilience


async def test_restart_and_remote_outage_serve_the_cached_approved_versions(remote, stores) -> None:
    src = make_source(remote, stores)
    await src.list_skills()
    await grant(stores, (await reviews(stores, ApprovalState.REQUESTED))[0])
    before = await names(src)
    assert set(before) == {"style-guide", "text-stats"}

    dead = make_source(remote, stores)
    dead.server = remote.spec()
    dead.server = type(dead.server)(
        dead.server.name, "http://127.0.0.1:1/mcp", dead.server.identity
    )
    assert await names(dead) == before  # fresh process, remote down: from the store
    assert (await dead.fetch("text-stats")).manifest.digest == before["text-stats"]


async def test_refresh_is_lazy_and_ttl_bound(remote, stores) -> None:
    now = [1000.0]
    src = make_source(remote, stores, refresh_s=60, clock=lambda: now[0])
    await src.list_skills()
    remote.write(SG, remote.read(SG) + "x\n")
    before = await names(src)
    assert await names(src) == before  # within the TTL: no new request
    now[0] += 61
    assert (await names(src))["style-guide"] != before["style-guide"]


async def test_a_skill_the_remote_withdraws_is_no_longer_offered(remote, stores) -> None:
    src = make_source(remote, stores)
    await src.list_skills()
    remote.remove("style-guide")
    await src.refresh()
    assert "style-guide" not in await names(src)
    with pytest.raises(SkillNotFoundError):
        await src.fetch("style-guide")


async def test_reviewers_policy_comes_from_the_source_config(remote, stores) -> None:
    pol = ApproverPolicy(roles=frozenset({"skill-reviewer"}), min_level=None)
    src = make_source(remote, stores, reviewers=pol)
    await src.list_skills()
    (rev,) = await reviews(stores, ApprovalState.REQUESTED)
    assert rev.approvers == pol


async def test_review_notifies_each_policy_recipient_once_and_resolves_on_reconcile(
    remote, stores
) -> None:
    pol = ApproverPolicy(roles=frozenset({"skill-reviewer"}), min_level="manager")
    src = make_source(remote, stores, reviewers=pol)
    await src.list_skills()
    await src.refresh()  # again: dedupe
    (rev,) = await reviews(stores, ApprovalState.REQUESTED)
    both = {"role:skill-reviewer", "role:manager"}
    got = await stores.notifications.list("x", both)
    assert {n.recipient for n in got} == both and len(got) == 2
    assert {n.dedupe_key for n in got} == {f"review:{rev.id}:{r}" for r in both}
    n = got[0]
    assert n.type == "skill_update" and n.approval_id == rev.id
    assert n.data["source"] == "mcp:skills" and n.data["skill"] == "text-stats"
    assert n.data["to_digest"] == rev.skill_digest[:12] and n.data["from_digest"] is None
    assert "script" in n.data["summary"]
    # decided outside ControlPlane (approval store only): the next refresh resolves them
    await stores.approvals.decide(rev.id, granted=True, decided_by="root")
    await src.refresh()
    assert await stores.notifications.list("x", both) == []
