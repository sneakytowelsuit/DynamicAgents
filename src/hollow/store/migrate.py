"""Tiny forward-only SQL migration runner.

Files are `migrations/NNNN_name.sql`, applied in filename order, each in its own transaction
together with its `schema_migrations` row, so a failure leaves nothing half-applied. Re-running
is a no-op. A transaction-level advisory lock serialises concurrent runners (e.g. two API
replicas booting at once).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import asyncpg

_LOCK_KEY = 0x686F6C6C6F77  # "hollow" as an int: any constant works, it just has to be shared


def default_migrations_dir() -> Path:
    """Wheel install: migrations ship inside the package; source checkout: repo-root/migrations."""
    here = Path(__file__).resolve().parent
    packaged = here / "migrations"
    return packaged if packaged.is_dir() else here.parents[2] / "migrations"


def discover(directory: Path) -> list[Path]:
    return sorted(p for p in directory.glob("*.sql") if p.name[:4].isdigit())


async def migrate_conn(conn: asyncpg.Connection, directory: Path | None = None) -> list[str]:
    """Apply pending migrations on `conn`; returns the names applied (empty if up to date)."""
    files = discover(directory or default_migrations_dir())
    applied_now: list[str] = []
    # Bootstrap table first, outside the per-file transactions.
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
    )
    for path in files:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _LOCK_KEY)
            # Checked AFTER taking the lock: a concurrent runner may have just applied it.
            done = await conn.fetchval(
                "SELECT 1 FROM schema_migrations WHERE version = $1", path.stem
            )
            if done:
                continue
            await conn.execute(path.read_text())
            await conn.execute("INSERT INTO schema_migrations (version) VALUES ($1)", path.stem)
            applied_now.append(path.stem)
    return applied_now


async def migrate(dsn: str, directory: Path | None = None) -> list[str]:
    conn = await asyncpg.connect(dsn)
    try:
        return await migrate_conn(conn, directory)
    finally:
        await conn.close()


def main(argv: list[str] | None = None) -> None:
    """`hollow-migrate [--dsn URL] [--dir PATH]` (dsn defaults to $HOLLOW_DATABASE_URL)."""
    parser = argparse.ArgumentParser(prog="hollow-migrate", description=__doc__)
    parser.add_argument("--dsn", default=os.environ.get("HOLLOW_DATABASE_URL"))
    parser.add_argument("--dir", type=Path, default=None, help="migrations directory")
    args = parser.parse_args(argv)
    if not args.dsn:
        parser.error("no database: pass --dsn or set HOLLOW_DATABASE_URL")
    applied = asyncio.run(migrate(args.dsn, args.dir))
    print("applied: " + ", ".join(applied) if applied else "up to date", file=sys.stdout)


if __name__ == "__main__":
    main()
