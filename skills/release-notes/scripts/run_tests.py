"""Demo test runner for the Dogwood release gate (demo/policies/release_after_tests.dw).

Pretends to run a test suite and reports a result. It exits non-zero when `failures` is above 0,
so a "failing run" is easy to produce in the demo.

Usage: run_tests.py SUITE [FAILURES]
"""
import sys


def main() -> int:
    suite = sys.argv[1] if len(sys.argv) > 1 else "all"
    failures = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 0
    if failures:
        print(f"{suite}: {failures} test(s) failed")
        return 1
    print(f"{suite}: all tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
