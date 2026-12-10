import pytest

from hollow.core.skills import SkillParseError, parse_skill_md, validate
from hollow.core.types import OnDeny

GOOD = """---
name: deploy-prod
description: Deploy things.
license: MIT
allowed-tools: Bash(git:*) Bash(git commit:*) Read
metadata:
  hollow-requires: "a b"
  hollow-on-deny: "ask"
  hollow-triggers: "\\\\bdeploy\\\\b"
bogus: 1
---
# Body
"""


def test_parse_good():
    r = parse_skill_md(GOOD, dir_name="deploy-prod")
    assert r.ok
    m = r.manifest
    assert m.requires == ("a", "b")
    assert m.on_deny is OnDeny.ASK
    assert m.allowed_tools == ("Bash(git:*)", "Bash(git commit:*)", "Read")
    assert m.triggers == "\\bdeploy\\b"
    assert any("bogus" in w for w in r.warnings)
    assert r.body.strip() == "# Body"


@pytest.mark.parametrize("name", ["Bad", "-a", "a-", "a--b", "a_b", "x" * 65, ""])
def test_bad_names(name):
    text = f'---\nname: "{name}"\ndescription: d\n---\n'
    assert validate(text)


def test_name_must_match_dir():
    probs = validate("---\nname: a\ndescription: d\n---\n", dir_name="b")
    assert any("match parent directory" in p for p in probs)


@pytest.mark.parametrize(
    "text",
    [
        "no frontmatter",
        "---\nname: a\n",
        "---\n: : [\n---\n",
        "---\n- list\n---\n",
        "---\nname: a\n---\n",
        "---\nname: a\ndescription: ''\n---\n",
        "---\nname: a\ndescription: " + "x" * 1025 + "\n---\n",
        "---\nname: a\ndescription: d\nmetadata: {k: 1}\n---\n",
        "---\nname: a\ndescription: d\nmetadata: {hollow-on-deny: nope}\n---\n",
        "---\nname: a\ndescription: d\nmetadata: {hollow-triggers: '('}\n---\n",
        "---\nname: a\ndescription: d\ncompatibility: " + "x" * 501 + "\n---\n",
    ],
)
def test_invalid_collects_problems(text):
    assert validate(text)


def test_strict_raises_with_problems():
    with pytest.raises(SkillParseError) as ei:
        parse_skill_md("---\nname: A\n---\n", strict=True)
    assert len(ei.value.problems) >= 2


def test_nonstrict_never_raises():
    assert parse_skill_md("garbage").manifest is None


def test_mcp_servers_of():
    from hollow.core.skills import mcp_servers_of
    from hollow.core.types import SkillManifest

    def m(v):
        return SkillManifest("a", "d", "t", metadata={} if v is None else {"hollow-mcp": v})

    assert mcp_servers_of(m(None)) == ()
    assert mcp_servers_of(m("tickets")) == ("tickets",)
    assert mcp_servers_of(m("tickets, billing tickets")) == ("tickets", "billing")
