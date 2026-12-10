"""S3SkillSource (stub). Same SkillSource interface; implementation is a later phase."""

from __future__ import annotations

from collections.abc import Sequence

from hollow.core.types import SkillBundle, SkillManifest

_MSG = "S3SkillSource is not implemented yet (planned: boto3, imported lazily)"


class S3SkillSource:
    """Skills stored as objects under `s3://bucket/prefix<skill>/...`.

    Planned: `list_skills` lists prefixes and reads each SKILL.md; `fetch` downloads every
    object under the skill prefix. boto3 will be imported lazily inside methods so the core
    keeps no hard dependency on it.
    """

    def __init__(
        self,
        bucket: str,
        prefix: str = "skills/",
        *,
        region: str | None = None,
        endpoint_url: str | None = None,
        name: str = "s3",
    ):
        self.bucket = bucket
        self.prefix = prefix
        self.region = region
        self.endpoint_url = endpoint_url
        self.name = name

    async def list_skills(self) -> Sequence[SkillManifest]:
        raise NotImplementedError(_MSG)

    async def fetch(self, name: str) -> SkillBundle:
        raise NotImplementedError(_MSG)
