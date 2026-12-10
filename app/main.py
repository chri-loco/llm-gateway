"""FastAPI application entrypoint."""

from importlib.metadata import version

from fastapi import FastAPI

APP_VERSION = version("llm-gateway")


def create_app() -> FastAPI:
    """Build the FastAPI application and register its routes.

    Returns:
        The configured FastAPI application.
    """
    application = FastAPI(title="llm-gateway", version=APP_VERSION)

    @application.get("/health", tags=["ops"])
    async def health() -> dict[str, str]:
        """Liveness probe.

        Returns:
            The service status and version.
        """
        return {"status": "ok", "version": APP_VERSION}

    return application


app = create_app()
