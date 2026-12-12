"""Demo "publish" step: echoes what would be published (nothing is sent anywhere).

Gated by the Dogwood policy demo/policies/release_after_tests.dw: it only runs after a passing
`run_tests` in the same session within the last hour.

Usage: publish_notes.py VERSION   (the notes arrive on stdin)
"""
import sys


def main() -> None:
    version = sys.argv[1] if len(sys.argv) > 1 else "unreleased"
    notes = sys.stdin.read().strip()
    print(f"Published release notes for {version} (demo: nothing was sent).")
    print(f"{len(notes.splitlines())} line(s) of notes.")


if __name__ == "__main__":
    main()
