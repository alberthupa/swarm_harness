"""Run an optional pytest marker suite, exiting 0 when no tagged tests exist yet."""

from __future__ import annotations

import subprocess
import sys


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("Usage: run_tagged_tests.py <marker> [extra pytest args...]", file=sys.stderr)
        return 2

    marker = argv[1]
    extra_args = argv[2:]
    cmd = [sys.executable, "-m", "pytest", "-m", marker, *extra_args]
    result = subprocess.run(cmd, check=False)
    if result.returncode == 5:
        print(f"No tests collected for optional marker '{marker}' (skipping cleanly).")
        return 0
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
