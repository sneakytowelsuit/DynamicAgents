"""Fixtures: a throwaway Postgres (from the nix-provided binaries) and a `stores` fixture
parametrized over the memory and postgres backends, so one suite checks both."""

from __future__ import annotations

import asyncio
import shutil
import socket
import subprocess
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from hollow.store import Stores, open_stores


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def pg_dsn() -> Iterator[str]:
    """Start a private Postgres on a random port; stop and delete it at session end."""
    initdb, pg_ctl = shutil.which("initdb"), shutil.which("pg_ctl")
    if not initdb or not pg_ctl:
        pytest.skip("initdb/pg_ctl not on PATH: enter the nix devShell (direnv) for Postgres tests")
    root = Path(tempfile.mkdtemp(prefix="hollowpg"))
    data, port = root / "data", _free_port()
    try:
        subprocess.run(
            [initdb, "-D", str(data), "-U", "hollow", "--auth=trust", "-E", "UTF8"],
            check=True, capture_output=True,
        )  # fmt: skip
        opts = f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories= -c fsync=off"
        subprocess.run(
            [pg_ctl, "-D", str(data), "-o", opts, "-l", str(root / "log"), "-w", "start"],
            check=True, capture_output=True,
        )  # fmt: skip
        try:
            createdb = shutil.which("createdb")
            assert createdb
            subprocess.run(
                [createdb, "-h", "127.0.0.1", "-p", str(port), "-U", "hollow", "hollow_test"],
                check=True, capture_output=True,
            )  # fmt: skip
            yield f"postgresql://hollow@127.0.0.1:{port}/hollow_test"
        finally:
            subprocess.run([pg_ctl, "-D", str(data), "-m", "immediate", "stop"], check=False,
                           capture_output=True)  # fmt: skip
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(params=["memory", "postgres"])
async def stores(request: pytest.FixtureRequest) -> AsyncIterator[Stores]:
    if request.param == "memory":
        async with open_stores(None) as s:
            yield s
        return
    dsn: str = request.getfixturevalue("pg_dsn")
    async with open_stores(dsn) as s:  # applies migrations (idempotent)
        pool = s.sessions._pool  # type: ignore[attr-defined]
        tables = await pool.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            " AND tablename <> 'schema_migrations'"
        )
        names = ", ".join(r["tablename"] for r in tables)
        await pool.execute(f"TRUNCATE {names} RESTART IDENTITY")  # isolation between tests
        yield s


@pytest.fixture
def backend(stores: Stores) -> str:
    return "postgres" if hasattr(stores.sessions, "_pool") else "memory"


async def settle(delay: float = 0.05) -> None:
    await asyncio.sleep(delay)
