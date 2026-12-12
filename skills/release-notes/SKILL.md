---
name: release-notes
description: Draft release notes from a list of changes. Use when the user asks for release notes, a changelog entry, or a "what's new" write-up for a version.
allowed-tools: mcp__skills__release_notes__format_notes mcp__skills__release_notes__run_tests mcp__skills__release_notes__publish_notes Read
metadata:
  hollow-requires: "release_approved"
  hollow-on-deny: "ask"
  hollow-triggers: "\\b(release notes?|changelog|what'?s new)\\b"
---

# Release notes

Gate: `release_approved` (asks for an approval; unavailable until granted).

1. Collect the changes, one per line, as `type: summary` (types: feat, fix, chore, docs).
2. Call the typed tool `mcp__skills__release_notes__format_notes` with `version` (e.g. `"1.2.0"`)
   and `changes` (an array of the `type: summary` lines). It returns the markdown.
3. Show its output to the user unchanged, then offer to adjust the wording.

Publishing (only when the user asks to publish or release):

4. Call `mcp__skills__release_notes__run_tests` (`suite`, e.g. `"unit"`) and read the result.
5. If the tests passed, call `mcp__skills__release_notes__publish_notes` with the `version` and the
   markdown as `notes`. An operator policy (a Dogwood gate) only lets this through after a passing
   test run in this session within the last hour; if it is refused, run the tests (again) and say
   so. If the tests failed, tell the user and do not try to publish.

This skill needs no shell: the formatter is a typed tool, served by hollow's `skills` MCP server
(`scripts/format_notes.py` + `scripts/format_notes.tool.json`).
