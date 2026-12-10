"""Token-bucket rate limiter on Redis: ``RateLimiter`` implementation.

The bucket of each key is a hash ``llmgw:rl:<key id>`` with ``tokens`` and ``ts``. A Lua script
reads, refills, takes and writes it in one atomic step, using the Redis server clock, so several
gateway instances share one limit without clock skew. The arithmetic is the one of
``app/domain/ratelimit.take_token``. A bucket is full again 60 s after its last use, so it expires
after 120 s: an expired bucket and a full one behave the same.
"""

from typing import Any

from redis.asyncio import Redis

from app.domain.ratelimit import RateDecision

RATE_PREFIX = "llmgw:rl:"

TAKE_TOKEN_LUA = """
local rpm = tonumber(ARGV[1])
local rate = rpm / 60.0
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then
  tokens = rpm
else
  tokens = math.min(rpm, tokens + math.max(0, now - ts) * rate)
end
local allowed = 0
local retry = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  retry = (1 - tokens) / rate
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('EXPIRE', KEYS[1], 120)
return {allowed, math.floor(tokens), tostring(retry)}
"""


def parse_reply(reply: Any, rpm: int) -> RateDecision:
    """Turn the script's ``{allowed, remaining, retry_after}`` into a decision.

    Args:
        reply: Script reply.
        rpm: Limit of the bucket.

    Returns:
        The decision.
    """
    allowed, remaining, retry = reply
    if isinstance(retry, bytes):
        retry = retry.decode()
    return RateDecision(
        allowed=bool(int(allowed)),
        limit=rpm,
        remaining=max(0, int(remaining)),
        retry_after_s=max(0.0, float(retry)),
    )


class RedisRateLimiter:
    """``RateLimiter`` running the token bucket inside Redis."""

    def __init__(self, redis: Redis) -> None:
        """Register the script (loaded lazily, then called by SHA).

        Args:
            redis: Async client.
        """
        self._script = redis.register_script(TAKE_TOKEN_LUA)

    async def take(self, key: str, rpm: int) -> RateDecision:
        """Take one token from the bucket of ``key``.

        Args:
            key: Bucket id.
            rpm: Requests per minute.

        Returns:
            The decision.
        """
        reply = await self._script(keys=[RATE_PREFIX + key], args=[rpm])
        return parse_reply(reply, rpm)
