#!/usr/bin/env python3
"""Run a command with a hard timeout, streaming output. Portable (no coreutils needed).

Usage: run_with_timeout.py <seconds> -- cmd args...
Exit codes: command's own code, or 124 on timeout.
"""
import subprocess
import sys

def main() -> int:
    if len(sys.argv) < 4 or sys.argv[2] != "--":
        print(__doc__, file=sys.stderr)
        return 2
    limit = float(sys.argv[1])
    cmd = sys.argv[3:]
    try:
        p = subprocess.run(cmd, timeout=limit)
        return p.returncode
    except subprocess.TimeoutExpired:
        print(f"[run_with_timeout] TIMEOUT after {limit}s: {' '.join(cmd)}", file=sys.stderr)
        return 124

if __name__ == "__main__":
    sys.exit(main())
