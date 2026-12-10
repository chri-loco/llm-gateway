"""Governance use case: authenticate virtual keys, enforce rate limits and budgets, manage keys.

Every chat request goes through ``AccessService.authorize`` before anything else runs. The order of
checks is: key (401), rate limit (429 ``rate_limit_exceeded``), budget (429 ``insufficient_quota``).

Availability choices:

- Key lookups are cached in process for ``cache_ttl_s`` (unknown keys too, so a client hammering
  with a bad key does not hammer Postgres). If the key store fails, a cached entry is used even
  when expired; an unknown key then gets 503.
- Rate limiter and spend store failures **fail open**: the request is served and a warning logged.
  Losing a limit for a few seconds is better than an outage of every client.
"""

import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from app.domain.access import (
    AccessDenied,
    ApiKey,
    AuthUnavailable,
    BudgetExceeded,
    InvalidKey,
    Principal,
    RateLimited,
    Tenant,
    display_prefix,
    hash_key,
    month_period,
    new_api_key,
)
from app.domain.ports import AccessEvents, KeyStore, RateLimiter, SpendStore

logger = logging.getLogger(__name__)

_Found = tuple[ApiKey, Tenant] | None


@dataclass(frozen=True)
class AccessGrant:
    """A request allowed through.

    Attributes:
        principal: Who is calling.
        headers: Rate-limit headers to return to the client.
    """

    principal: Principal
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class IssuedKey:
    """A key just created.

    Attributes:
        key: The plaintext key: shown once, never stored.
        api_key: The stored key.
    """

    key: str
    api_key: ApiKey


@dataclass(frozen=True)
class TenantStatus:
    """Budget position of a tenant in the current period.

    Attributes:
        tenant: The tenant.
        period: ``YYYY-MM``.
        spent_usd: Spending so far; None when budgets are not tracked or the store failed.
    """

    tenant: Tenant
    period: str
    spent_usd: Decimal | None


@dataclass
class _CacheEntry:
    """A cached key lookup.

    Attributes:
        expires_at: Monotonic time after which the entry is refreshed.
        found: Key and tenant, or None for an unknown key.
    """

    expires_at: float
    found: _Found


class AccessService:
    """Authorize requests and manage virtual keys, tenants and budgets."""

    def __init__(
        self,
        keys: KeyStore,
        clock: Callable[[], datetime],
        limiter: RateLimiter | None = None,
        spend: SpendStore | None = None,
        default_rpm: int = 60,
        cache_ttl_s: float = 30.0,
        monotonic: Callable[[], float] = time.monotonic,
        random_token: Callable[[], str] = lambda: secrets.token_urlsafe(32),
        max_cached: int = 10_000,
        events: AccessEvents | None = None,
    ) -> None:
        """Wire the service.

        Args:
            keys: Key and tenant store.
            clock: Current UTC time (budget period, creation and revocation times).
            limiter: Rate limiter; None disables rate limiting.
            spend: Spend store; None disables budget enforcement.
            default_rpm: Requests per minute of keys without their own limit.
            cache_ttl_s: Lifetime of cached key lookups.
            monotonic: Monotonic seconds, for cache expiry.
            random_token: Source of key randomness.
            max_cached: Cache size cap; the cache is cleared when it is reached.
            events: Receives refusals, for metrics.
        """
        self._keys = keys
        self._clock = clock
        self._limiter = limiter
        self._spend = spend
        self._default_rpm = default_rpm
        self._cache_ttl_s = cache_ttl_s
        self._monotonic = monotonic
        self._random_token = random_token
        self._max_cached = max_cached
        self._cache: dict[str, _CacheEntry] = {}
        self._events = events

    async def authorize(self, raw_key: str | None) -> AccessGrant:
        """Check the key, then the rate limit, then the budget.

        Args:
            raw_key: Bearer token sent by the client, or None.

        Returns:
            The caller and the rate-limit headers.

        Raises:
            InvalidKey: 401 for a missing, unknown or revoked key.
            AccessDenied: Any refusal, re-raised after it is reported to ``events``:
                ``InvalidKey`` (401), ``AuthUnavailable`` (503), ``RateLimited`` and
                ``BudgetExceeded`` (429).
        """
        tenant: str | None = None
        try:
            if not raw_key:
                raise InvalidKey("missing API key: send 'Authorization: Bearer <key>'")
            found = await self._lookup(hash_key(raw_key))
            if found is None or not found[0].active:
                raise InvalidKey()
            key, owner = found
            tenant = key.tenant
            principal = Principal(
                key_id=key.id,
                key_prefix=key.prefix,
                tenant=key.tenant,
                rpm_limit=key.rpm_limit or self._default_rpm,
                monthly_budget_usd=owner.monthly_budget_usd,
            )
            headers = await self._check_rate(principal)
            await self._check_budget(principal)
        except AccessDenied as denied:
            if self._events is not None:
                self._events.denied(denied.code, tenant)
            raise
        return AccessGrant(principal, headers)

    async def _lookup(self, key_hash: str) -> _Found:
        """Find a key, through the in-process cache.

        Args:
            key_hash: Hash of the presented key.

        Returns:
            Key and tenant, or None if unknown.

        Raises:
            AuthUnavailable: 503 when the store fails and nothing is cached.
        """
        now = self._monotonic()
        entry = self._cache.get(key_hash)
        if entry is not None and entry.expires_at > now:
            return entry.found
        try:
            found = await self._keys.find_key(key_hash)
        except Exception:
            if entry is not None:
                logger.warning("key store failed; using a stale cached key", exc_info=True)
                return entry.found
            logger.warning("key store failed; cannot verify key", exc_info=True)
            raise AuthUnavailable() from None
        if len(self._cache) >= self._max_cached:
            self._cache.clear()
        self._cache[key_hash] = _CacheEntry(now + self._cache_ttl_s, found)
        return found

    async def _check_rate(self, principal: Principal) -> dict[str, str]:
        """Take a token from the key's bucket.

        Args:
            principal: The caller.

        Returns:
            Rate-limit headers (empty when disabled or the limiter failed).

        Raises:
            RateLimited: 429 when the bucket is empty.
        """
        if self._limiter is None:
            return {}
        try:
            decision = await self._limiter.take(str(principal.key_id), principal.rpm_limit)
        except Exception:
            logger.warning("rate limiter failed; allowing the request", exc_info=True)
            return {}
        if not decision.allowed:
            raise RateLimited(decision)
        return decision.headers()

    async def _check_budget(self, principal: Principal) -> None:
        """Refuse when the tenant has used its budget for the current month.

        The check runs before the request, so the request that crosses the budget is served:
        overshoot is at most one request per concurrent caller.

        Args:
            principal: The caller.

        Raises:
            BudgetExceeded: 429 ``insufficient_quota`` when the budget is used up.
        """
        budget = principal.monthly_budget_usd
        if self._spend is None or budget is None:
            return
        period = month_period(self._clock())
        try:
            spent = await self._spend.spent(principal.tenant, period)
        except Exception:
            logger.warning("spend store failed; allowing the request", exc_info=True)
            return
        if spent >= budget:
            raise BudgetExceeded(principal.tenant, spent, budget, period)

    def _evict(self, match: Callable[[ApiKey, Tenant], bool]) -> None:
        """Drop cached lookups so a change applies at once on this instance.

        Other instances see it when their cache entry expires (``cache_ttl_s``).

        Args:
            match: Selects the entries to drop.
        """
        stale = [h for h, e in self._cache.items() if e.found is not None and match(*e.found)]
        for key_hash in stale:
            del self._cache[key_hash]

    async def create_key(self, tenant: str, name: str, rpm_limit: int | None = None) -> IssuedKey:
        """Create a key for a tenant (created on the fly if new).

        Args:
            tenant: Tenant billed.
            name: Human label.
            rpm_limit: Requests per minute; None for the default.

        Returns:
            The plaintext key (to hand to the client once) and the stored key.
        """
        key = new_api_key(self._random_token)
        stored = await self._keys.create_key(
            tenant, name, display_prefix(key), hash_key(key), rpm_limit, self._clock()
        )
        return IssuedKey(key=key, api_key=stored)

    async def list_keys(self, tenant: str | None = None) -> list[ApiKey]:
        """List keys, newest first.

        Args:
            tenant: Only this tenant's keys; None for all.

        Returns:
            The keys (never their plaintext or hash).
        """
        return await self._keys.list_keys(tenant)

    async def revoke_key(self, key_id: int) -> ApiKey | None:
        """Revoke a key.

        Args:
            key_id: Key to revoke.

        Returns:
            The revoked key, or None if it does not exist.
        """
        revoked = await self._keys.revoke_key(key_id, self._clock())
        self._evict(lambda key, _: key.id == key_id)
        return revoked

    async def set_budget(self, tenant: str, monthly_budget_usd: Decimal | None) -> Tenant:
        """Set or remove a tenant's monthly budget.

        Args:
            tenant: Tenant name (created if new).
            monthly_budget_usd: New budget; None for unlimited.

        Returns:
            The updated tenant.
        """
        updated = await self._keys.set_budget(tenant, monthly_budget_usd)
        self._evict(lambda _, t: t.name == tenant)
        return updated

    async def tenant_status(self, tenant: str) -> TenantStatus | None:
        """Budget and spending of a tenant this month.

        Args:
            tenant: Tenant name.

        Returns:
            The status, or None if the tenant does not exist.
        """
        found = await self._keys.get_tenant(tenant)
        if found is None:
            return None
        period = month_period(self._clock())
        spent: Decimal | None = None
        if self._spend is not None:
            try:
                spent = await self._spend.spent(tenant, period)
            except Exception:
                logger.warning("spend store failed", exc_info=True)
        return TenantStatus(tenant=found, period=period, spent_usd=spent)
