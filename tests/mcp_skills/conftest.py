from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from hollow.store import Stores, open_stores

from .rig import Remote, serve


@pytest.fixture
def remote(tmp_path: Path) -> Iterator[Remote]:
    with serve(tmp_path) as r:
        yield r


@pytest.fixture
async def stores() -> AsyncIterator[Stores]:
    async with open_stores(None) as s:
        yield s
