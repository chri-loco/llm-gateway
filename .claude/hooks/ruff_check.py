"""PostToolUse hook: lint the Python file Claude just wrote or edited.

Reads the hook payload from stdin. Exit code 2 sends ruff's output back to Claude
so it fixes lint/docstring errors immediately.
"""

import json
import subprocess
import sys

payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig") or "{}")
file_path = (payload.get("tool_input") or {}).get("file_path", "")

if not file_path.endswith(".py"):
    sys.exit(0)

result = subprocess.run(
    [sys.executable, "-m", "ruff", "check", "--quiet", file_path],
    capture_output=True,
    text=True,
)
if result.returncode != 0:
    sys.stderr.write(f"ruff check failed on {file_path}:\n{result.stdout}{result.stderr}")
    sys.exit(2)
