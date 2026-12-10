"""GitSkillSource (stub). Same SkillSource interface; implementation is a later phase."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from hollow.core.types import SkillBundle, SkillManifest

_MSG = "GitSkillSource is not implemented yet (planned: shallow clone/fetch, then LocalSkillSource)"


class GitSkillSource:
    """Skills in a git repository at `ref` (branch, tag or commit), under `subdir`.

    Planned: shallow-clone into `cache_dir`, check out `ref`, and delegate to a
    LocalSkillSource over `<checkout>/<subdir>`. Pin `ref` to a commit for reproducibility.
    """

    def __init__(
        self,
        url: str,
        ref: str = "main",
        *,
        subdir: str = "",
        cache_dir: str | Path | None = None,
        name: str = "git",
    ):
        self.url = url
        self.ref = ref
        self.subdir = subdir
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.name = name

    async def list_skills(self) -> Sequence[SkillManifest]:
        raise NotImplementedError(_MSG)

    async def fetch(self, name: str) -> SkillBundle:
        raise NotImplementedError(_MSG)
