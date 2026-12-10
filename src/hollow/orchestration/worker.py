"""`hollow-temporal-worker`: a standalone Temporal worker (workflows + activities).

Needs the same env as the API for stores/runtime: HOLLOW_DATABASE_URL (must be Postgres: an
in-memory store cannot be shared between processes) and HOLLOW_RUNTIME_URL/HOLLOW_RUNTIME_SECRET.
Temporal: HOLLOW_TEMPORAL_ADDRESS / _NAMESPACE / _TASK_QUEUE (or hollow.yaml's orchestrator).

Run it with `orchestrator.embed_worker: false` on the API. Caveat: reminder *notifications* live
in the API's memory, so a standalone worker can time reminders but not show them (logs only).
"""

from __future__ import annotations

import asyncio
import logging
import os

from hollow.core.config import load_config
from hollow.host import HttpRuntimeClient
from hollow.host.stores import open_stores
from hollow.orchestration.activities import HollowActivities
from hollow.orchestration.config import config_from_env
from hollow.orchestration.temporal import connect, make_worker


async def amain() -> None:
    cfg = load_config(os.environ.get("HOLLOW_CONFIG", "hollow.yaml"))
    tcfg = config_from_env(cfg).temporal
    dsn = os.environ.get("HOLLOW_DATABASE_URL")
    if not dsn:
        raise SystemExit("HOLLOW_DATABASE_URL is required (the worker shares the API's database)")
    url, secret = os.environ.get("HOLLOW_RUNTIME_URL"), os.environ.get("HOLLOW_RUNTIME_SECRET")
    if not url or not secret:
        raise SystemExit("HOLLOW_RUNTIME_URL and HOLLOW_RUNTIME_SECRET are required")
    stores = await open_stores(dsn)
    client = HttpRuntimeClient(url, secret)
    try:
        tc = await connect(tcfg)
        logging.getLogger(__name__).info(
            "worker on %s ns=%s queue=%s", tcfg.address, tcfg.namespace, tcfg.task_queue
        )
        await make_worker(tc, tcfg, HollowActivities(stores, client)).run()
    finally:
        await client.aclose()
        await stores.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(amain())


if __name__ == "__main__":
    main()
