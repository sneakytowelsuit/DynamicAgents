"""Durable state behind the interfaces in hollow.core.types: memory or Postgres.

async with open_stores(None) as stores: ...                  # in-memory (tests, REPL)
async with open_stores("postgresql://localhost:5433/hollow") as stores: ...
stores = await open_stores(dsn); ...; await stores.aclose()   # same thing, manual lifecycle
"""

from hollow.store.stores import Stores, open_stores

__all__ = ["Stores", "open_stores"]
