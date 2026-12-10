"""LocalSkillSource: a directory whose subdirectories are skills (each has a SKILL.md)."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

from hollow.core.skills import SKILL_FILE
from hollow.core.types import SkillBundle, SkillManifest
from hollow.sources.base import (
    SkillNotFoundError,
    SkillSourceError,
    bundle_from_files,
    is_within,
    require_valid_name,
)

log = logging.getLogger(__name__)
_SKIP_DIRS = frozenset({".git", "__pycache__", "node_modules"})


class LocalSkillSource:
    """Reads skills from `root/<skill>/SKILL.md`. Invalid skills are skipped with a warning
    when listing (or raise if `strict_listing`). Symlinks that resolve outside the skill
    directory are rejected."""

    def __init__(
        self, root: str | Path = "skills", *, name: str = "local", strict_listing: bool = False
    ):
        self.root = Path(root)
        self.name = name
        self.strict_listing = strict_listing

    async def list_skills(self) -> Sequence[SkillManifest]:
        if not self.root.is_dir():
            return []
        out: list[SkillManifest] = []
        for child in sorted(self.root.iterdir()):
            if not (child / SKILL_FILE).is_file() or child.name.startswith("."):
                continue
            try:
                out.append(self._load(child.name).manifest)
            except SkillSourceError as e:
                if self.strict_listing:
                    raise
                log.warning("skipping skill %s: %s", child.name, e)
        return out

    async def fetch(self, name: str) -> SkillBundle:
        require_valid_name(name)  # also rules out traversal like "../x"
        return self._load(name)

    def _load(self, name: str) -> SkillBundle:
        skill_dir = self.root / name
        if not skill_dir.is_dir() or not (skill_dir / SKILL_FILE).is_file():
            raise SkillNotFoundError(f"skill {name!r} not found in {self.root}")
        if not is_within(skill_dir, self.root):
            raise SkillSourceError(f"skill {name!r} resolves outside {self.root}")
        files = self._read_files(skill_dir)
        return bundle_from_files(files, dir_name=name, source=self.name)

    def _read_files(self, skill_dir: Path) -> dict[str, bytes]:
        files: dict[str, bytes] = {}
        stack = [skill_dir]
        while stack:
            current = stack.pop()
            for entry in sorted(current.iterdir()):
                if entry.name in _SKIP_DIRS:
                    continue
                if entry.is_symlink() and not is_within(entry, skill_dir):
                    raise SkillSourceError(f"symlink escapes skill dir: {entry}")
                if entry.is_symlink() and entry.is_dir():
                    continue  # never follow directory symlinks
                if entry.is_dir():
                    stack.append(entry)
                elif entry.is_file():
                    files[entry.relative_to(skill_dir).as_posix()] = entry.read_bytes()
        return files
