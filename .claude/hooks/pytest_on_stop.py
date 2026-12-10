"""Stop hook: run the unit test suite before Claude ends a turn.

Skipped when no Python/config file changed since the last commit, so plain Q&A
turns stay fast. Exit code 2 blocks the stop and sends the failures back to Claude.
"""

import json
import subprocess
import sys

payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig") or "{}")

# Already continuing because of this hook: let Claude stop to avoid an endless loop.
if payload.get("stop_hook_active"):
    sys.exit(0)

changed = subprocess.run(
    ["git", "status", "--porcelain", "--untracked-files=all"],
    capture_output=True,
    text=True,
).stdout.splitlines()
relevant = [line for line in changed if line.rstrip().endswith((".py", ".toml", ".lock"))]
if not relevant:
    sys.exit(0)

result = subprocess.run(
    [sys.executable, "-m", "pytest", "-q", "-m", "not integration", "--no-header"],
    capture_output=True,
    text=True,
)
# 5 = no tests collected: not a failure for the hook.
if result.returncode not in (0, 5):
    sys.stderr.write("pytest is red, fix before finishing:\n" + result.stdout[-4000:])
    sys.exit(2)
