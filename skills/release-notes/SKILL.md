---
name: release-notes
description: Draft release notes from a list of changes. Use when the user asks for release notes, a changelog entry, or a "what's new" write-up for a version.
allowed-tools: mcp__skills__release_notes__format_notes Read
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

This skill needs no shell: the formatter is a typed tool, served by hollow's `skills` MCP server
(`scripts/format_notes.py` + `scripts/format_notes.tool.json`).
