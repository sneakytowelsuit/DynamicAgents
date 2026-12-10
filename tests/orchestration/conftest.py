"""A real local Temporal dev server for the workflow tests.

temporalio's own test helper downloads a server binary, which cannot run on NixOS. Instead we
start the nix-provided `temporal server start-dev` ourselves (in-memory, headless, random port)
and connect normal clients to it. Skips cleanly when the CLI or temporalio is missing.
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import time
from collections.abc import Iterator

import pytest

pytest.importorskip("temporalio")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def temporal_address() -> Iterator[str]:
    exe = shutil.which("temporal")
    if not exe:
        pytest.skip("`temporal` CLI not on PATH (enter the nix devShell)")
    port = _free_port()
    proc = subprocess.Popen(
        [exe, "server", "start-dev", "--headless", "--ip", "127.0.0.1", "--port", str(port),
         "--log-level", "error"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        deadline = time.time() + 40
        while time.time() < deadline:
            if proc.poll() is not None:
                pytest.skip("temporal dev server exited on startup")
            with socket.socket() as s:
                s.settimeout(0.5)
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.3)
        else:
            pytest.skip("temporal dev server did not start in time")
        time.sleep(1.0)  # port open slightly before the default namespace is ready
        yield f"127.0.0.1:{port}"
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
