---
name: release-notes
description: Draft release notes from a list of changes. Use when the user asks for release notes, a changelog entry, or a "what's new" write-up for a version.
allowed-tools: Bash(printf:*) Bash(python3 .claude/skills/release-notes/scripts/:*) Read
metadata:
  hollow-requires: "release_approved"
  hollow-on-deny: "ask"
  hollow-triggers: "\\b(release notes?|changelog|what'?s new)\\b"
---

# Release notes

Gate: `release_approved` (asks for an approval; unavailable until granted).

1. Collect the changes, one per line, as `type: summary` (types: feat, fix, chore, docs).
2. Run the formatter, passing the version and the lines on stdin. Use this exact command
   shape (relative path, no extra interpreter flags): the sandbox only permits this form.

   ```
   printf '%s\n' "feat: add X" "fix: repair Y" | python3 .claude/skills/release-notes/scripts/format_notes.py 1.2.0
   ```

3. Show its output to the user unchanged, then offer to adjust the wording.

The script is the only shell command this skill allows.
