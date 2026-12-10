"""DatabaseSkillSource (stub). Same SkillSource interface; implementation is a later phase."""

from __future__ import annotations

from collections.abc import Sequence

from hollow.core.types import SkillBundle, SkillManifest

_MSG = "DatabaseSkillSource is not implemented yet (planned: SQLAlchemy/asyncpg, imported lazily)"


class DatabaseSkillSource:
    """Skills stored as rows of a table with one row per file:
    `(skill TEXT, path TEXT, content BYTEA, PRIMARY KEY (skill, path))`.

    Planned: `list_skills` reads each skill's SKILL.md row; `fetch` selects all rows for the
    skill. The driver is imported lazily inside methods.
    """

    def __init__(
        self,
        dsn: str,
        *,
        table: str = "skill_files",
        skill_column: str = "skill",
        path_column: str = "path",
        content_column: str = "content",
        name: str = "db",
    ):
        self.dsn = dsn
        self.table = table
        self.skill_column = skill_column
        self.path_column = path_column
        self.content_column = content_column
        self.name = name

    async def list_skills(self) -> Sequence[SkillManifest]:
        raise NotImplementedError(_MSG)

    async def fetch(self, name: str) -> SkillBundle:
        raise NotImplementedError(_MSG)
