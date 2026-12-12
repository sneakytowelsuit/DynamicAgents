"""Shared helpers for skill sources: errors, path safety, bundle building, materialization."""

from __future__ import annotations

import hashlib
import logging
import shutil
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path, PurePosixPath

from hollow.core.skills import SKILL_FILE, SkillParseError, parse_skill_md, validate_skill_name
from hollow.core.types import SkillBundle, SkillManifest
from hollow.sources.origin import origin_of, tag_skill_md

log = logging.getLogger(__name__)


class SkillSourceError(Exception):
    """Any failure reading from / writing skills (bad name, traversal, backend error)."""


class SkillNotFoundError(SkillSourceError):
    """The requested skill does not exist in this source."""


def check_relpath(rel: str) -> PurePosixPath:
    """Validate a bundle-relative path: relative, no '..', no empty/NUL/backslash parts."""
    if not rel or "\x00" in rel or "\\" in rel:
        raise SkillSourceError(f"invalid file path {rel!r}")
    p = PurePosixPath(rel)
    if p.is_absolute() or any(part in ("..", "") for part in p.parts):
        raise SkillSourceError(f"unsafe file path {rel!r}")
    return p


def require_valid_name(name: str) -> None:
    problems = validate_skill_name(name)
    if problems:
        raise SkillSourceError(f"invalid skill name: {'; '.join(problems)}")


def is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def compute_digest(files: Mapping[str, bytes]) -> str:
    """sha256 over path-sorted (relpath, bytes) pairs; length-prefixed so boundaries can't blur."""
    h = hashlib.sha256()
    for rel in sorted(files):
        name = rel.encode()
        h.update(len(name).to_bytes(8, "big") + name)
        h.update(len(files[rel]).to_bytes(8, "big") + files[rel])
    return h.hexdigest()


def bundle_from_files(
    files: Mapping[str, bytes], *, dir_name: str, source: str, strict: bool = True
) -> SkillBundle:
    """Build a SkillBundle from raw files (backend-agnostic). Raises SkillSourceError."""
    for rel in files:
        check_relpath(rel)
    if SKILL_FILE not in files:
        raise SkillSourceError(f"skill {dir_name!r} has no {SKILL_FILE}")
    try:
        parsed = parse_skill_md(
            files[SKILL_FILE].decode("utf-8"), dir_name=dir_name, source=source, strict=strict
        )
    except (UnicodeDecodeError, SkillParseError) as e:
        raise SkillSourceError(f"skill {dir_name!r}: {e}") from e
    if parsed.manifest is None:
        raise SkillSourceError(f"skill {dir_name!r}: {'; '.join(parsed.problems)}")
    for w in parsed.warnings:
        log.warning("skill %s: %s", dir_name, w)
    manifest = replace(parsed.manifest, digest=compute_digest(files))
    return SkillBundle(manifest=manifest, files=dict(files))


def manifest_from_files(
    files: Mapping[str, bytes], *, dir_name: str, source: str
) -> SkillManifest | None:
    """Like bundle_from_files but returns None (and logs) for an invalid skill."""
    try:
        return bundle_from_files(files, dir_name=dir_name, source=source).manifest
    except SkillSourceError as e:
        log.warning("skipping invalid skill: %s", e)
        return None


def materialize(
    bundles: Iterable[SkillBundle], dest_dir: Path, *, prune: bool = False
) -> list[Path]:
    """Write each bundle to `dest_dir/<name>/...`. Returns the skill directories written.

    Existing skill dirs of the same name are replaced. With `prune`, skill dirs in `dest_dir`
    that are not in `bundles` are removed (so hidden skills from earlier turns disappear).
    Refuses unsafe names/paths and never writes outside `dest_dir`.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    root = dest_dir.resolve()
    written: list[Path] = []
    for bundle in bundles:
        name = bundle.manifest.name
        require_valid_name(name)
        skill_dir = root / name
        if skill_dir.is_symlink():
            raise SkillSourceError(f"refusing to write through symlink {skill_dir}")
        if skill_dir.exists():
            shutil.rmtree(skill_dir)
        origin = origin_of(bundle.manifest)
        for rel, data in bundle.files.items():
            if origin is not None and rel == SKILL_FILE:
                data = tag_skill_md(data, origin)  # the model must see where it came from
            target = skill_dir.joinpath(*check_relpath(rel).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            if not is_within(target.parent, skill_dir):  # defence in depth; check_relpath
                raise SkillSourceError(f"path escapes skill dir: {rel!r}")
            target.write_bytes(data)
            if data.startswith(b"#!"):
                target.chmod(0o755)
        written.append(skill_dir)
    if prune:
        keep = {p.name for p in written}
        for child in root.iterdir():
            if child.name not in keep:
                if child.is_symlink() or child.is_file():
                    child.unlink()
                else:
                    shutil.rmtree(child)
    return written
