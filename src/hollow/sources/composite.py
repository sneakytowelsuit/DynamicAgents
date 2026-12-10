"""CompositeSkillSource: merge several sources into one."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from hollow.core.types import SkillBundle, SkillManifest, SkillSource
from hollow.sources.base import SkillNotFoundError, SkillSourceError

OnConflict = Literal["error", "first"]


class CompositeSkillSource:
    """Lists the union of `sources`. On a name collision: `error` raises SkillSourceError
    when listing; `first` keeps the earliest source's skill. fetch tries sources in order."""

    def __init__(
        self,
        sources: Sequence[SkillSource],
        *,
        on_conflict: OnConflict = "error",
        name: str = "composite",
    ):
        self.sources = list(sources)
        self.on_conflict = on_conflict
        self.name = name

    async def list_skills(self) -> Sequence[SkillManifest]:
        seen: dict[str, SkillManifest] = {}
        for src in self.sources:
            for m in await src.list_skills():
                if m.name in seen:
                    if self.on_conflict == "error":
                        raise SkillSourceError(
                            f"skill {m.name!r} provided by both "
                            f"{seen[m.name].source!r} and {m.source!r}"
                        )
                    continue
                seen[m.name] = m
        return list(seen.values())

    async def fetch(self, name: str) -> SkillBundle:
        for src in self.sources:
            try:
                return await src.fetch(name)
            except SkillNotFoundError:
                continue
        raise SkillNotFoundError(f"skill {name!r} not found in any source")
