"""SEP-2640 client (hollow.sources.skills_sep) against the demo server, plus entry validation."""

from __future__ import annotations

import dataclasses
import hashlib
from pathlib import Path

import pytest
from mcp.shared.exceptions import MCPError

from hollow.core.types import Credential, IdentityMode
from hollow.gateway.downstream import http_connector
from hollow.sources.skills_sep import (
    EXTENSION_ID,
    SkillProtocolError,
    SkillsClient,
    SkillVerificationError,
    parse_entry,
)

from .rig import Remote, serve

CRED = Credential("t", IdentityMode.AGENT, "hollow-agent")


def sha(b: bytes) -> str:
    return "sha256:" + hashlib.sha256(b).hexdigest()


def good_entry(**over):
    skill_md = b"---\nname: demo\ndescription: d\n---\nhi\n"
    e = {
        "uri": "skill://demo/SKILL.md",
        "frontmatter": {"name": "demo", "description": "d"},
        "resources": [{"uri": "skill://demo/SKILL.md", "digest": sha(skill_md), "size": 33}],
    }
    e.update(over)
    return e


async def test_negotiates_the_extension_and_lists_with_digests(remote: Remote) -> None:
    async with http_connector(remote.spec(), CRED) as client:
        sc = SkillsClient(client)
        assert sc.has_extension
        assert EXTENSION_ID in (client.server_capabilities.extensions or {})
        entries = {e.name: e for e in await sc.list_entries()}
    assert set(entries) == {"style-guide", "text-stats"}
    ts = entries["text-stats"]
    assert ts.uri == "skill://text-stats/SKILL.md" and ts.verified
    assert {f.rel for f in ts.files} == {
        "SKILL.md",
        "scripts/word_stats.py",
        "scripts/word_stats.tool.json",
    }
    py = next(f for f in ts.files if f.rel.endswith(".py"))
    assert (
        py.digest
        == hashlib.sha256(
            (remote.root / "text-stats/scripts/word_stats.py").read_bytes()
        ).hexdigest()
    )
    assert py.size == (remote.root / "text-stats/scripts/word_stats.py").stat().st_size


async def test_get_returns_one_entry_and_unknown_is_invalid_params(remote: Remote) -> None:
    async with http_connector(remote.spec(), CRED) as client:
        sc = SkillsClient(client)
        e = await sc.get_entry("skill://style-guide/SKILL.md")
        assert e.name == "style-guide"
        with pytest.raises(MCPError) as ei:
            await sc.get_entry("skill://nope/SKILL.md")
        assert ei.value.error.code == -32602


async def test_fetch_files_verifies_and_returns_exact_bytes(remote: Remote) -> None:
    async with http_connector(remote.spec(), CRED) as client:
        sc = SkillsClient(client)
        (e,) = [x for x in await sc.list_entries() if x.name == "text-stats"]
        files = await sc.fetch_files(e)
    assert files["SKILL.md"] == (remote.root / "text-stats/SKILL.md").read_bytes()
    assert set(files) == {f.rel for f in e.files}


async def test_a_digest_mismatch_fails_closed(remote: Remote) -> None:
    async with http_connector(remote.spec(), CRED) as client:
        sc = SkillsClient(client)
        (e,) = [x for x in await sc.list_entries() if x.name == "text-stats"]
        bad = dataclasses.replace(
            e,
            files=tuple(
                dataclasses.replace(f, digest="0" * 64) if f.rel.endswith(".py") else f
                for f in e.files
            ),
        )
        with pytest.raises(SkillVerificationError, match="sha256"):
            await sc.fetch_files(bad)
        short = dataclasses.replace(
            e, files=tuple(dataclasses.replace(f, size=(f.size or 0) + 1) for f in e.files)
        )
        with pytest.raises(SkillVerificationError, match="size"):
            await sc.fetch_files(short)


async def test_frontmatter_must_match_the_listing(remote: Remote) -> None:
    async with http_connector(remote.spec(), CRED) as client:
        sc = SkillsClient(client)
        (e,) = [x for x in await sc.list_entries() if x.name == "style-guide"]
        lie = dataclasses.replace(e, frontmatter={**(e.frontmatter or {}), "description": "other"})
        with pytest.raises(SkillVerificationError, match="frontmatter"):
            await sc.fetch_files(lie)


async def test_fallback_to_resources_list_without_the_extension(tmp_path: Path) -> None:
    with serve(tmp_path, advertise=False) as remote:
        async with http_connector(remote.spec(), CRED) as client:
            sc = SkillsClient(client)
            assert not sc.has_extension
            entries = {e.name: e for e in await sc.list_entries()}
            assert set(entries) == {"style-guide", "text-stats"}
            assert not entries["text-stats"].verified  # no server-supplied digests
            files = await sc.fetch_files(entries["text-stats"])
            assert "scripts/word_stats.py" in files


def test_demo_server_requires_a_token_unless_auth_is_none(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    from hollow_demo.skills_server.server import create_app

    root = tmp_path / "skills"
    root.mkdir()
    with TestClient(create_app(root, auth="jwt")) as c:
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "skills/list"})
        assert r.status_code == 401
        bad = c.post("/mcp", headers={"Authorization": "Bearer nope"}, json={"jsonrpc": "2.0"})
        assert bad.status_code == 401
        assert c.get("/healthz").status_code == 200


def test_entry_validation() -> None:
    assert parse_entry(good_entry()).name == "demo"
    with pytest.raises(SkillProtocolError, match="dynamic"):
        parse_entry(good_entry(resources="dynamic"))
    with pytest.raises(SkillProtocolError, match="resources"):
        parse_entry({k: v for k, v in good_entry().items() if k != "resources"})
    with pytest.raises(SkillProtocolError, match="does not match"):
        parse_entry(good_entry(frontmatter={"name": "other", "description": "d"}))
    with pytest.raises(SkillProtocolError, match="must include SKILL.md"):
        parse_entry(good_entry(resources=[]))
    with pytest.raises(SkillProtocolError, match="outside the skill"):
        e = good_entry()
        e["resources"].append({"uri": "skill://other/x.md", "digest": sha(b""), "size": 0})
        parse_entry(e)
    with pytest.raises(SkillProtocolError, match="digest"):
        e = good_entry()
        e["resources"][0]["digest"] = "md5:abc"
        parse_entry(e)
    with pytest.raises(SkillProtocolError):  # traversal in a file path
        e = good_entry()
        e["resources"].append({"uri": "skill://demo/../x", "digest": sha(b""), "size": 0})
        parse_entry(e)
    # nested skill paths: the last segment is the name
    nested = good_entry(
        uri="skill://acme/billing/demo/SKILL.md",
        resources=[
            {
                "uri": "skill://acme/billing/demo/SKILL.md",
                "digest": sha(b"x"),
                "size": 1,
            }
        ],
    )
    assert parse_entry(nested).skill_path == "acme/billing/demo"
