"""Sandbox runners for skill scripts (docs/identity.md "Skill script isolation").

A skill script is reviewed content but still untrusted code, and the gateway process holds the
actor signing key and other secrets. `ScriptSandbox.wrap` turns the plain command into the
command that actually runs:

* `NoSandbox`: unchanged. Same uid and filesystem as the gateway (scrubbed env only).
* `BwrapSandbox` (bubblewrap): new user/pid/ipc/uts (and, unless allowed, net) namespaces; only
  the skill's own directory (read-only), a private tmpfs `/tmp` (also cwd and HOME), a private
  `/proc` and `/dev`, and read-only system paths for the interpreter are visible. The repo,
  `.state/`, the user's home and the signing key do not exist inside. `--die-with-parent`.

`resolve_sandbox` picks one from config (`script_sandbox: auto | bwrap | none`).
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

log = logging.getLogger(__name__)

SandboxMode = Literal["auto", "bwrap", "none"]

#: Read-only system paths the interpreter and coreutils need, bound when they exist.
SYSTEM_RO = ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/nix/store", "/etc/ld.so.cache")


class SandboxUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Launch:
    argv: list[str]
    env: dict[str, str]
    cwd: Path


class ScriptSandbox(Protocol):
    name: str

    def wrap(
        self, cmd: Sequence[str], *, skill_dir: Path, env: Mapping[str, str], workspace: Path
    ) -> Launch: ...


class NoSandbox:
    name = "none"

    def wrap(
        self, cmd: Sequence[str], *, skill_dir: Path, env: Mapping[str, str], workspace: Path
    ) -> Launch:
        return Launch(list(cmd), dict(env), workspace)


def _under(path: Path, roots: Sequence[Path]) -> bool:
    return any(path == r or r in path.parents for r in roots)


class BwrapSandbox:
    name = "bwrap"

    def __init__(self, bwrap: str, *, network: bool = False, proc: bool = True):
        self.bwrap = bwrap
        self.network = network
        # A fresh /proc needs a mount that rootless containers (podman/docker default masks)
        # refuse; then the sandbox has no /proc at all, never the gateway's.
        self.proc = proc

    def wrap(
        self, cmd: Sequence[str], *, skill_dir: Path, env: Mapping[str, str], workspace: Path
    ) -> Launch:
        skill_dir = skill_dir.resolve()
        ro: list[Path] = [Path(p) for p in SYSTEM_RO if os.path.exists(p)]
        exe = Path(cmd[0])
        if not exe.is_absolute():
            found = shutil.which(cmd[0], path=env.get("PATH"))
            exe = Path(found) if found else exe
        real = exe.resolve()
        extra = [real.parent, Path(sys.base_prefix)] if real.is_absolute() else []
        for p in extra:
            if p.exists() and not _under(p, ro):
                ro.append(p)
        a = [self.bwrap, "--die-with-parent", "--new-session", "--unshare-all"]
        if self.network:
            a.append("--share-net")
        a += ["--clearenv"]
        inner_env = {**env, "HOME": "/tmp", "TMPDIR": "/tmp"}
        for k, v in inner_env.items():
            a += ["--setenv", k, v]
        # /tmp first: a skill directory that lives under it is bound on top afterwards.
        a += ["--tmpfs", "/tmp", *(["--proc", "/proc"] if self.proc else []), "--dev", "/dev"]
        for p in ro:
            a += ["--ro-bind", str(p), str(p)]
        a += ["--ro-bind", str(skill_dir), str(skill_dir), "--chdir", "/tmp", "--"]
        return Launch([*a, str(real if exe.is_absolute() else exe), *cmd[1:]], inner_env, workspace)


def _probe(bwrap: str, *, proc: bool = True) -> str | None:
    """None when bwrap can create the namespaces and mounts we need here, else why not.
    Probes the same mount kinds `wrap` uses (tmpfs, dev and, with `proc`, a fresh /proc)."""
    true = shutil.which("true") or "/bin/true"
    mounts = ["--tmpfs", "/tmp", *(["--proc", "/proc"] if proc else []), "--dev", "/dev"]
    args = [bwrap, "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/", *mounts, "--", true]
    try:
        r = subprocess.run(args, capture_output=True, timeout=10, check=False)  # noqa: S603
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"{type(e).__name__}: {e}"
    if r.returncode != 0:
        return r.stderr.decode(errors="replace").strip()[:300] or f"exit {r.returncode}"
    return None


def resolve_sandbox(mode: SandboxMode = "auto", *, network: bool = False) -> ScriptSandbox:
    """`none` -> NoSandbox. `bwrap` -> bubblewrap or SandboxUnavailable (refuse to start).
    `auto` -> bubblewrap when it is on PATH and works here, else NoSandbox with a loud warning."""
    if mode == "none":
        log.warning("script_sandbox: none. Skill scripts run with the gateway's uid and files.")
        return NoSandbox()
    exe = shutil.which("bwrap")
    why = "bwrap is not on PATH" if exe is None else _probe(exe)
    if exe is not None and why is None:
        return BwrapSandbox(exe, network=network)
    if exe is not None and _probe(exe, proc=False) is None:
        log.warning(
            "script_sandbox: bwrap cannot mount a fresh /proc here (%s); skill scripts run "
            "sandboxed without /proc.",
            why,
        )
        return BwrapSandbox(exe, network=network, proc=False)
    if mode == "bwrap":
        raise SandboxUnavailable(f"script_sandbox: bwrap requested but unusable: {why}")
    log.warning(
        "SKILL SCRIPTS ARE NOT SANDBOXED (script_sandbox: auto fell back to none: %s). A skill "
        "script can read anything this process can, including the actor signing key. Install "
        "bubblewrap and allow user namespaces, or set script_sandbox explicitly.",
        why,
    )
    return NoSandbox()
