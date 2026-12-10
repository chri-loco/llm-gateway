"""Create a local ``.env`` from ``.env.example``, filling required secrets with random values.

Never overwrites an existing ``.env`` and never prints secret values. Run with ``make env``.
"""

import secrets
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

SECRET_KEYS = ("POSTGRES_PASSWORD", "REDIS_PASSWORD")


def _random_secret() -> str:
    """Generate a URL-safe random secret.

    Returns:
        A random string of about 32 characters (24 bytes of entropy).
    """
    return secrets.token_urlsafe(24)


def render_env(
    example: str,
    secret_keys: Iterable[str] = SECRET_KEYS,
    make_secret: Callable[[], str] = _random_secret,
) -> str:
    """Render ``.env`` content from the ``.env.example`` text.

    Args:
        example: Content of ``.env.example``.
        secret_keys: Variables that get a random value when left empty in the example.
        make_secret: Factory for secret values (injectable for tests).

    Returns:
        The ``.env`` content; non-secret lines are copied unchanged.
    """
    keys = set(secret_keys)
    lines = []
    for line in example.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() in keys and not value.strip():
            line = f"{key.strip()}={make_secret()}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def init_env(root: Path) -> bool:
    """Create ``root/.env`` from ``root/.env.example`` if it does not exist.

    Args:
        root: Repository root containing ``.env.example``.

    Returns:
        True if ``.env`` was created, False if it already existed.
    """
    target = root / ".env"
    if target.exists():
        return False
    example = (root / ".env.example").read_text(encoding="utf-8")
    target.write_text(render_env(example), encoding="utf-8")
    return True


def main() -> int:
    """Entry point: create ``.env`` at the repository root.

    Returns:
        Process exit code.
    """
    created = init_env(Path(__file__).resolve().parent.parent)
    print(".env created with random local secrets" if created else ".env exists, left untouched")
    return 0


if __name__ == "__main__":
    sys.exit(main())
