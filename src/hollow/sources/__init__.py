"""Skill sources. LocalSkillSource is the default; s3/db/git are stubs."""

from hollow.sources.base import (
    SkillNotFoundError,
    SkillSourceError,
    compute_digest,
    materialize,
)
from hollow.sources.composite import CompositeSkillSource
from hollow.sources.db import DatabaseSkillSource
from hollow.sources.git import GitSkillSource
from hollow.sources.local import LocalSkillSource
from hollow.sources.s3 import S3SkillSource

__all__ = [
    "CompositeSkillSource",
    "DatabaseSkillSource",
    "GitSkillSource",
    "LocalSkillSource",
    "S3SkillSource",
    "SkillNotFoundError",
    "SkillSourceError",
    "compute_digest",
    "materialize",
]
