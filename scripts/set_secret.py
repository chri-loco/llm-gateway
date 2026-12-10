"""Write one secret into the local ``.env`` without ever printing it.

Usage::

    uv run python scripts/set_secret.py LLMGW_PROVIDER_API_KEY            # value from the clipboard
    uv run python scripts/set_secret.py LLMGW_PROVIDER_API_KEY --stdin    # value from stdin

The value never appears in the terminal, in shell history or in the chat with an assistant:
only its length is reported.
"""

import argparse
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def upsert_env_line(content: str, key: str, value: str) -> str:
    """Set ``key=value`` in ``.env`` content, replacing an existing assignment or appending one.

    Args:
        content: Current ``.env`` content (may be empty).
        key: Variable name, e.g. ``LLMGW_PROVIDER_API_KEY``.
        value: Secret value; must be a single line.

    Returns:
        The updated content, ending with a newline.

    Raises:
        ValueError: If the key is not an upper-case env var name, or the value is empty
            or spans several lines.
    """
    if not _KEY_RE.match(key):
        raise ValueError(f"invalid variable name: {key!r}")
    if not value or "\n" in value or "\r" in value:
        raise ValueError("value must be a non-empty single line")
    lines = content.splitlines()
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    replaced = False
    for i, line in enumerate(lines):
        if pattern.match(line):
            lines[i] = f"{key}={value}"
            replaced = True
    if not replaced:
        lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


def read_clipboard() -> str:
    """Read the Windows/macOS/Linux clipboard as text.

    Returns:
        The clipboard text, stripped of surrounding whitespace.
    """
    if sys.platform == "win32":
        cmd = ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"]
    elif sys.platform == "darwin":
        cmd = ["pbpaste"]
    else:
        cmd = ["xclip", "-selection", "clipboard", "-o"]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def set_secret(
    env_path: Path, key: str, read_value: Callable[[], str], expect_prefix: str = ""
) -> int:
    """Store a secret in ``env_path``, creating the file if needed.

    Args:
        env_path: Path of the ``.env`` file.
        key: Variable name to set.
        read_value: Callable returning the secret (clipboard or stdin reader).
        expect_prefix: If set, refuse values not starting with it (e.g. ``gsk_`` for Groq), so
            whatever else is on the clipboard is never written.

    Returns:
        Length of the stored value, the only thing safe to report.

    Raises:
        ValueError: If the value does not start with ``expect_prefix``.
    """
    value = read_value().strip()
    if expect_prefix and not value.startswith(expect_prefix):
        raise ValueError(f"value does not start with {expect_prefix!r}; nothing written")
    current = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    env_path.write_text(upsert_env_line(current, key, value), encoding="utf-8")
    return len(value)


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and store the secret in the repository ``.env``.

    Args:
        argv: Command-line arguments; defaults to ``sys.argv[1:]``.

    Returns:
        Process exit code: 0 on success, 1 on invalid input.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("key", help="variable name, e.g. LLMGW_PROVIDER_API_KEY")
    parser.add_argument("--stdin", action="store_true", help="read the value from stdin")
    parser.add_argument("--expect-prefix", default="", help="refuse values without this prefix")
    args = parser.parse_args(argv)
    reader = (lambda: sys.stdin.read()) if args.stdin else read_clipboard
    env_path = Path(__file__).resolve().parent.parent / ".env"
    try:
        length = set_secret(env_path, args.key, reader, args.expect_prefix)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{args.key} set in .env ({length} characters, value not shown)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
