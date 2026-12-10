"""Group `type: summary` lines from stdin into markdown release notes.

Usage: format_notes.py VERSION
"""
import sys
from datetime import date

TITLES = {"feat": "Features", "fix": "Fixes", "docs": "Docs", "chore": "Maintenance"}


def main() -> None:
    version = sys.argv[1] if len(sys.argv) > 1 else "unreleased"
    groups: dict[str, list[str]] = {}
    for line in sys.stdin:
        kind, _, text = line.strip().partition(":")
        if not text:
            kind, text = "chore", line.strip()
        if text:
            groups.setdefault(kind.strip().lower(), []).append(text.strip())
    print(f"## {version} ({date.today().isoformat()})")
    for kind in [*TITLES, *(k for k in groups if k not in TITLES)]:
        if kind in groups:
            print(f"\n### {TITLES.get(kind, kind.title())}")
            for t in groups[kind]:
                print(f"- {t}")


if __name__ == "__main__":
    main()
