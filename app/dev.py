"""Development server launcher, exposed as ``uv run dev``."""

import uvicorn

from app.config import get_settings


def main() -> None:
    """Run the gateway with uvicorn, configured from the environment."""
    settings = get_settings()
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.reload,
    )
