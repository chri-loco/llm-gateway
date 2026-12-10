"""Monthly spend per tenant on Redis, rebuilt from the SQL ledger: ``SpendStore`` + ``UsageSink``.

``llmgw:spend:<tenant>:<YYYY-MM>`` holds the tenant's list-price spend of the month (answers,
verifier calls and rejected cascade answers). Budget checks read it on every request, so it must
be one Redis ``GET``, not a SQL ``SUM``.

- **Read** (``spent``): if the counter is missing (first use, Redis restart, eviction), it is
  rebuilt from the ledger with ``SET NX`` and a 40-day TTL, so the ledger stays the source of truth.
- **Write** (``record``): after each request, the cost is added with ``INCRBYFLOAT``, but only if
  the counter exists. A missing counter is not created from a single request: the next read
  rebuilds it from the ledger, which already has that request (the ledger sink runs first).

A request recorded between the ledger sum and the ``SET NX`` can be missed once; the drift is one
request and disappears when the counter expires.
"""

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from decimal import Decimal

from redis.asyncio import Redis

from app.domain.access import month_bounds, month_period
from app.domain.usage import UsageRecord

SPEND_PREFIX = "llmgw:spend:"
SPEND_TTL_S = 40 * 86_400

INCR_IF_EXISTS_LUA = """
if redis.call('EXISTS', KEYS[1]) == 1 then
  return redis.call('INCRBYFLOAT', KEYS[1], ARGV[1])
end
return false
"""

LedgerTotal = Callable[[str, datetime, datetime], Awaitable[Decimal]]


def spend_key(tenant: str, period: str) -> str:
    """Redis key of a tenant's spend in a period.

    Args:
        tenant: Tenant name.
        period: ``YYYY-MM``.

    Returns:
        The key.
    """
    return f"{SPEND_PREFIX}{tenant}:{period}"


def record_cost(record: UsageRecord) -> Decimal:
    """What a request cost the tenant at list price.

    Args:
        record: Usage record.

    Returns:
        Answer, verifier and rejected small-tier (cascade escalation) costs; unknown prices count
        as zero.
    """
    costs = (record.cost_usd, record.verifier_cost_usd, record.escalation_cost_usd)
    return sum((c for c in costs if c is not None), Decimal(0))


class RedisSpendStore:
    """Spend counters: read by the budget check, incremented by the usage pipeline."""

    def __init__(self, redis: Redis, ledger_total: LedgerTotal | None = None) -> None:
        """Bind the store.

        Args:
            redis: Async client.
            ledger_total: Sums the ledger for a tenant and time range; None starts missing
                counters at zero (no ledger).
        """
        self._redis = redis
        self._ledger_total = ledger_total
        self._incr = redis.register_script(INCR_IF_EXISTS_LUA)

    async def spent(self, tenant: str, period: str) -> Decimal:
        """Spend of a tenant in a period, rebuilding the counter from the ledger if missing.

        Args:
            tenant: Tenant name.
            period: ``YYYY-MM``.

        Returns:
            The spend.
        """
        key = spend_key(tenant, period)
        value = await self._redis.get(key)
        if value is not None:
            return Decimal(value.decode() if isinstance(value, bytes) else value)
        total = Decimal(0)
        if self._ledger_total is not None:
            total = await self._ledger_total(tenant, *month_bounds(period))
        if await self._redis.set(key, str(total), nx=True, ex=SPEND_TTL_S):
            return total
        return await self.spent(tenant, period)

    async def record(self, record: UsageRecord) -> None:
        """Add the request's cost to its tenant's counter, if the counter exists.

        Args:
            record: Usage record.
        """
        await self.record_many([record])

    async def record_many(self, records: Sequence[UsageRecord]) -> None:
        """Add the costs of several records, one increment per tenant and period.

        Args:
            records: Usage records.
        """
        totals: dict[str, Decimal] = {}
        for record in records:
            cost = record_cost(record)
            if cost > 0:
                key = spend_key(record.tenant, month_period(record.created_at))
                totals[key] = totals.get(key, Decimal(0)) + cost
        for key, cost in totals.items():
            await self._incr(keys=[key], args=[str(cost)])
