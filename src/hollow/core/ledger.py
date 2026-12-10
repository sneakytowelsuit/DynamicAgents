"""SessionLedger: which tools a session may use (base tools + tools unlocked by skills).

Pattern grammar (spec `allowed-tools` examples):
  `Read`            whole tool
  `Bash(git:*)`     tool whose primary argument starts with `git` (word boundary)
  `Bash(ls)`        exact argument; `Read(/docs/*)` fnmatch glob on the argument
  `mcp__srv__*`     glob on the tool name
Tool names differ per harness, so the argument-extractor table is pluggable.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from fnmatch import fnmatchcase
from typing import Any

from hollow.core.types import SkillManifest

ArgExtractor = Callable[[Mapping[str, Any]], str | None]


def _first_of(*keys: str) -> ArgExtractor:
    def extract(tool_input: Mapping[str, Any]) -> str | None:
        for k in keys:
            v = tool_input.get(k)
            if isinstance(v, str):
                return v
        return None

    return extract


#: Defaults use Claude Code tool names; pass `extractors=` to add/override for other harnesses.
DEFAULT_EXTRACTORS: Mapping[str, ArgExtractor] = {
    "Bash": _first_of("command"),
    "Read": _first_of("file_path", "path"),
    "Write": _first_of("file_path", "path"),
    "Edit": _first_of("file_path", "path"),
    "MultiEdit": _first_of("file_path", "path"),
    "NotebookEdit": _first_of("notebook_path", "file_path"),
    "Glob": _first_of("pattern", "path"),
    "Grep": _first_of("pattern", "path"),
    "LS": _first_of("path"),
    "WebFetch": _first_of("url"),
}

# Shell constructs that start a new command. Substitution openers are included so the inner
# command is checked too. Deliberately quote-unaware: a quoted ';' just makes us stricter.
_SEPARATORS = re.compile(r"&&|\|\||(?<![>&])&(?![>&])|[;|\n`()]")


_SHELL_TOOLS = frozenset({"bash", "shell", "run_command"})


_PARENT_SEGMENT = re.compile(r"(^|/|\s)\.\.(/|\s|$)")
# File redirections can write/read anywhere regardless of the command prefix; only allow
# pure fd duplication like `2>&1` / `>&2`.
_FD_DUP = re.compile(r"\d?>&\d")
_REDIRECT = re.compile(r"[<>]")


def has_file_redirection(segment: str) -> bool:
    return bool(_REDIRECT.search(_FD_DUP.sub("", segment)))


def split_shell_segments(command: str) -> list[str]:
    return [s.strip() for s in _SEPARATORS.split(command) if s.strip()]


def _parse_pattern(pattern: str) -> tuple[str, str | None]:
    pattern = pattern.strip()
    if pattern.endswith(")") and "(" in pattern:
        tool, _, rest = pattern.partition("(")
        return tool, rest[:-1]
    return pattern, None


def _arg_matches(arg_pattern: str, arg: str) -> bool:
    if arg_pattern.endswith(":*"):
        prefix = arg_pattern[:-2]
        if not arg.startswith(prefix):
            return False
        rest = arg[len(prefix) :]
        if _PARENT_SEGMENT.search(rest):
            return False  # `scripts/:*` must not reach `scripts/../../elsewhere`
        return rest == "" or rest[0].isspace() or rest[0] == "/" or prefix.endswith("/")
    return fnmatchcase(arg, arg_pattern)


class SessionLedger:
    """Per-session capability ledger. Not thread-safe; one per session."""

    def __init__(
        self,
        base_tools: Sequence[str] = (),
        *,
        extractors: Mapping[str, ArgExtractor] | None = None,
    ):
        self._base = frozenset(base_tools)
        self._unlocked: dict[str, tuple[str, ...]] = {}
        self._extractors: dict[str, ArgExtractor] = {**DEFAULT_EXTRACTORS, **(extractors or {})}

    def base_tools(self) -> frozenset[str]:
        return self._base

    def unlock(self, skill: SkillManifest) -> None:
        if skill.allowed_tools:
            self._unlocked[skill.name] = tuple(skill.allowed_tools)

    def unlocked_by(self) -> Mapping[str, tuple[str, ...]]:
        return dict(self._unlocked)

    def permits(self, tool_name: str, tool_input: Mapping[str, Any]) -> bool:
        if any(self._base_matches(p, tool_name) for p in self._base):
            return True
        patterns = [p for ps in self._unlocked.values() for p in ps]
        parsed = [_parse_pattern(p) for p in patterns]
        candidates = [(t, a) for t, a in parsed if fnmatchcase(tool_name, t)]
        if not candidates:
            return False
        if any(a is None for _, a in candidates):
            return True
        arg_patterns = [a for _, a in candidates if a is not None]
        extract = self._extractors.get(tool_name)
        arg = extract(tool_input) if extract else None
        if arg is None:
            return False
        if tool_name.lower() in _SHELL_TOOLS:
            segments = split_shell_segments(arg)
            return bool(segments) and all(
                not has_file_redirection(seg) and any(_arg_matches(a, seg) for a in arg_patterns)
                for seg in segments
            )
        return any(_arg_matches(a, arg) for a in arg_patterns)

    @staticmethod
    def _base_matches(pattern: str, tool_name: str) -> bool:
        tool, arg = _parse_pattern(pattern)
        return arg is None and fnmatchcase(tool_name, tool)


