from pathlib import Path

import pytest

from hollow.core.types import SkillBundle, SkillManifest
from hollow.sources import (
    CompositeSkillSource,
    DatabaseSkillSource,
    GitSkillSource,
    LocalSkillSource,
    S3SkillSource,
    SkillNotFoundError,
    SkillSourceError,
    compute_digest,
    materialize,
)


def mk(root: Path, name: str, desc="d", extra=None):
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\nbody")
    for rel, data in (extra or {}).items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_bytes(data)


async def test_local_list_fetch(tmp_path):
    mk(tmp_path, "alpha", extra={"scripts/run.py": b"#!/bin/sh\n", "ref/a.md": b"x"})
    mk(tmp_path, "beta")
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "SKILL.md").write_text("junk")
    (tmp_path / "wrongname").mkdir()
    (tmp_path / "wrongname" / "SKILL.md").write_text("---\nname: other\ndescription: d\n---\n")
    src = LocalSkillSource(tmp_path)
    assert [m.name for m in await src.list_skills()] == ["alpha", "beta"]
    b = await src.fetch("alpha")
    assert set(b.files) == {"SKILL.md", "scripts/run.py", "ref/a.md"}
    assert b.manifest.source == "local"
    with pytest.raises(SkillNotFoundError):
        await src.fetch("nope")
    with pytest.raises(SkillSourceError):
        await src.fetch("bad")
    with pytest.raises(SkillSourceError):
        await LocalSkillSource(tmp_path, strict_listing=True).list_skills()


async def test_local_missing_root(tmp_path):
    assert await LocalSkillSource(tmp_path / "none").list_skills() == []


@pytest.mark.parametrize("name", ["../x", "a/b", "/etc", "..", "A"])
async def test_local_traversal_names(tmp_path, name):
    mk(tmp_path, "alpha")
    with pytest.raises(SkillSourceError):
        await LocalSkillSource(tmp_path / "alpha").fetch(name)


async def test_local_symlink_escape(tmp_path):
    root = tmp_path / "root"
    secret = tmp_path / "secret.txt"
    secret.write_text("s")
    mk(root, "alpha")
    (root / "alpha" / "link").symlink_to(secret)
    with pytest.raises(SkillSourceError, match="symlink"):
        await LocalSkillSource(root).fetch("alpha")
    # whole skill dir symlinked outside
    outside = tmp_path / "outside"
    mk(outside, "evil")
    (root / "evil").symlink_to(outside / "evil")
    with pytest.raises(SkillSourceError):
        await LocalSkillSource(root).fetch("evil")
    # internal symlink is fine; dir symlinks are not followed
    (root / "alpha" / "link").unlink()
    (root / "alpha" / "inner").write_text("i")
    (root / "alpha" / "ok").symlink_to(root / "alpha" / "inner")
    (root / "alpha" / "sub").mkdir()
    (root / "alpha" / "dirlink").symlink_to(root / "alpha" / "sub", target_is_directory=True)
    b = await LocalSkillSource(root).fetch("alpha")
    assert "ok" in b.files and not any(f.startswith("dirlink") for f in b.files)


async def test_composite(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    mk(a, "one", desc="from a")
    mk(b, "one", desc="from b")
    mk(b, "two")
    sa, sb = LocalSkillSource(a, name="A"), LocalSkillSource(b, name="B")
    with pytest.raises(SkillSourceError, match="one"):
        await CompositeSkillSource([sa, sb]).list_skills()
    c = CompositeSkillSource([sa, sb], on_conflict="first")
    ms = {m.name: m for m in await c.list_skills()}
    assert ms["one"].description == "from a" and "two" in ms
    assert (await c.fetch("two")).manifest.source == "B"
    with pytest.raises(SkillNotFoundError):
        await c.fetch("zzz")


def bundle(name, files):
    return SkillBundle(SkillManifest(name, "d", "t"), files)


def test_materialize(tmp_path):
    dest = tmp_path / "out"
    (dest / "stale").mkdir(parents=True)
    materialize([bundle("a", {"SKILL.md": b"x", "scripts/r.sh": b"#!/bin/sh\n"})], dest, prune=True)
    assert (dest / "a" / "SKILL.md").read_bytes() == b"x"
    assert (dest / "a" / "scripts" / "r.sh").stat().st_mode & 0o100
    assert not (dest / "stale").exists()
    materialize([bundle("a", {"SKILL.md": b"y"})], dest)
    assert not (dest / "a" / "scripts").exists()


@pytest.mark.parametrize("rel", ["../evil", "/abs", "a/../../x", "", "a\\b"])
def test_materialize_unsafe_paths(tmp_path, rel):
    with pytest.raises(SkillSourceError):
        materialize([bundle("a", {rel: b"x"})], tmp_path / "out")
    assert not (tmp_path / "evil").exists()


def test_materialize_unsafe_name(tmp_path):
    with pytest.raises(SkillSourceError):
        materialize([bundle("../x", {"SKILL.md": b"x"})], tmp_path / "out")


@pytest.mark.parametrize(
    "src",
    [S3SkillSource("b"), DatabaseSkillSource("postgresql://x"), GitSkillSource("https://x/y.git")],
)
async def test_stubs(src):
    with pytest.raises(NotImplementedError):
        await src.list_skills()
    with pytest.raises(NotImplementedError):
        await src.fetch("a")


async def test_digest_is_stable_and_tracks_content(tmp_path):
    mk(tmp_path, "alpha", extra={"scripts/run.py": b"v1", "ref/a.md": b"x"})
    src = LocalSkillSource(tmp_path)
    (m,) = await src.list_skills()
    assert m.digest and len(m.digest) == 64
    assert (await src.fetch("alpha")).manifest.digest == m.digest  # same in list and fetch
    assert (await LocalSkillSource(tmp_path).list_skills())[0].digest == m.digest
    (tmp_path / "alpha" / "scripts" / "run.py").write_bytes(b"v2")
    assert (await src.list_skills())[0].digest != m.digest
    (tmp_path / "alpha" / "scripts" / "run.py").write_bytes(b"v1")
    assert (await src.list_skills())[0].digest == m.digest
    # file boundaries matter: moving bytes between files changes the digest
    assert compute_digest({"a": b"bc", "d": b""}) != compute_digest({"a": b"b", "d": b"c"})
    assert compute_digest({"a": b"1", "b": b"2"}) == compute_digest({"b": b"2", "a": b"1"})
