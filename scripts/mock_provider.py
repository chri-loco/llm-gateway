"""Mock OpenAI-compatible provider for benchmarks: a fixed answer after a fixed delay.

Benchmarks against a real provider measure the provider: its latency varies by hundreds of
milliseconds and free tiers allow a few requests per minute. Pointing the gateway at this mock
(``LLMGW_PROVIDER_BASE_URL=http://127.0.0.1:9100/v1``) isolates what the gateway itself adds.
The answer content is ``NO``, so a semantic-cache candidate is always rejected by the verifier and
every miss stays a miss (deterministic benchmarks).

Run: ``uv run python scripts/mock_provider.py [--port 9100] [--delay-ms 0]``.
"""

import argparse
import asyncio
import time
import uuid
from collections.abc import Sequence
from typing import Any

import uvicorn
from fastapi import FastAPI

ANSWER = "NO"


def completion(model: str, content: str = ANSWER) -> dict[str, Any]:
    """Build a chat completion like OpenAI's, with a usage block.

    Args:
        model: Model echoed back.
        content: Assistant text.

    Returns:
        The response body.
    """
    return {
        "id": f"chatcmpl-mock-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
    }


def create_mock(delay_ms: float = 0.0) -> FastAPI:
    """Build the mock app.

    Args:
        delay_ms: Simulated provider latency per request.

    Returns:
        A FastAPI app serving ``POST /v1/chat/completions``.
    """
    app = FastAPI(title="mock-provider")

    @app.post("/v1/chat/completions")
    async def chat(body: dict[str, Any]) -> dict[str, Any]:
        """Answer any chat completion with the fixed answer.

        Args:
            body: Request body (only ``model`` is read).

        Returns:
            The completion.
        """
        if delay_ms:
            await asyncio.sleep(delay_ms / 1000)
        return completion(str(body.get("model", "mock")))

    return app


def main(argv: Sequence[str] | None = None) -> None:
    """Command-line entry point: serve the mock until interrupted.

    Args:
        argv: Arguments; defaults to ``sys.argv[1:]``.
    """
    parser = argparse.ArgumentParser(description="Mock OpenAI-compatible provider.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9100)
    parser.add_argument("--delay-ms", type=float, default=0.0)
    args = parser.parse_args(argv)
    uvicorn.run(
        create_mock(args.delay_ms),
        host=args.host,
        port=args.port,
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    main()
