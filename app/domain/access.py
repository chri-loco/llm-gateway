"""Access control model: virtual API keys, tenants, budgets, and why a request is refused.

A virtual key (``llmgw_<random>``) identifies one client of one tenant. The client sends it as
``Authorization: Bearer <key>``, exactly where the OpenAI SDKs put their API key, so adopting the
gateway needs no code change. Only a SHA-256 hash of the key is stored: the key carries 256 bits of
randomness, so a fast unsalted hash cannot be brute-forced and lookups stay a single index hit.
The tenant comes from the key, never from a header, so a client cannot bill another tenant.
"""

import hashlib
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.ratelimit import RateDecision

KEY_PREFIX = "llmgw_"
DISPLAY_CHARS = 12


def new_api_key(random_token: Callable[[], str]) -> str:
    """Create a key from a random token.

    Args:
        random_token: Returns a URL-safe random string (``secrets.token_urlsafe(32)``).

    Returns:
        ``llmgw_<token>``.
    """
    return KEY_PREFIX + random_token()


def hash_key(key: str) -> str:
    """Hash a key for storage and lookup.

    Args:
        key: Plaintext key.

    Returns:
        Hex SHA-256 digest.
    """
    return hashlib.sha256(key.encode()).hexdigest()


def display_prefix(key: str) -> str:
    """Non-secret beginning of a key, to recognise it in listings and logs.

    Args:
        key: Plaintext key.

    Returns:
        The first characters of the key.
    """
    return key[:DISPLAY_CHARS]


def bearer_token(authorization: str | None) -> str | None:
    """Extract the token of an ``Authorization: Bearer`` header.

    Args:
        authorization: Header value.

    Returns:
        The token, or None if the header is missing or not a bearer token.
    """
    if not authorization:
        return None
    scheme, _, token = authorization.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    return token


def month_period(now: datetime) -> str:
    """Budget period of a moment: the calendar month, in UTC.

    Args:
        now: Timezone-aware datetime.

    Returns:
        ``YYYY-MM``.
    """
    return f"{now.year:04d}-{now.month:02d}"


def month_bounds(period: str) -> tuple[datetime, datetime]:
    """UTC start (inclusive) and end (exclusive) of a budget period.

    Args:
        period: ``YYYY-MM``.

    Returns:
        First instant of the month and first instant of the next month. A malformed period
        raises ``ValueError`` (from ``strptime``).
    """
    start = datetime.strptime(period, "%Y-%m").replace(tzinfo=UTC)
    if start.month == 12:
        return start, start.replace(year=start.year + 1, month=1)
    return start, start.replace(month=start.month + 1)


class ApiKey(BaseModel):
    """A virtual key, as stored (never the plaintext).

    Attributes:
        id: Database id.
        tenant: Tenant the key bills to.
        name: Human label, e.g. ``search-backend``.
        prefix: First characters of the key, for display.
        rpm_limit: Requests per minute allowed; None uses the gateway default.
        created_at: Creation time.
        revoked_at: Revocation time; None while active.
    """

    model_config = ConfigDict(frozen=True)

    id: int
    tenant: str
    name: str
    prefix: str
    rpm_limit: int | None = Field(default=None, ge=1)
    created_at: datetime
    revoked_at: datetime | None = None

    @property
    def active(self) -> bool:
        """Whether the key may be used.

        Returns:
            True until it is revoked.
        """
        return self.revoked_at is None


class Tenant(BaseModel):
    """A team or app that owns keys and pays for their traffic.

    Attributes:
        name: Tenant name (also the ``tenant`` of usage records).
        monthly_budget_usd: Spending cap per calendar month at list price; None = unlimited.
    """

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, max_length=128)
    monthly_budget_usd: Decimal | None = Field(default=None, ge=0)


class Principal(BaseModel):
    """Who is calling, once the key is verified.

    Attributes:
        key_id: Id of the key used.
        key_prefix: Its display prefix.
        tenant: Tenant billed.
        rpm_limit: Effective requests-per-minute limit.
        monthly_budget_usd: Tenant budget, if any.
    """

    model_config = ConfigDict(frozen=True)

    key_id: int
    key_prefix: str
    tenant: str
    rpm_limit: int
    monthly_budget_usd: Decimal | None = None


class AccessDenied(Exception):  # noqa: N818 - domain wording: the request is denied
    """A request refused before reaching any provider, in OpenAI error format.

    Attributes:
        status_code: HTTP status (401 or 429).
        error_type: OpenAI error type.
        code: OpenAI error code.
        message: Human explanation (never contains the key).
        headers: Extra response headers (``Retry-After``, rate-limit headers).
    """

    def __init__(
        self,
        status_code: int,
        error_type: str,
        code: str,
        message: str,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Describe the refusal.

        Args:
            status_code: HTTP status.
            error_type: OpenAI error type.
            code: OpenAI error code.
            message: Explanation.
            headers: Extra response headers.
        """
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.code = code
        self.message = message
        self.headers = dict(headers or {})


class AuthUnavailable(AccessDenied):
    """503: the key store cannot be reached to verify an unknown key."""

    def __init__(self) -> None:
        """Build the refusal."""
        super().__init__(503, "api_error", "auth_unavailable", "cannot verify API key right now")


class InvalidKey(AccessDenied):
    """401: missing, unknown or revoked key."""

    def __init__(self, message: str = "invalid or revoked API key") -> None:
        """Build the refusal.

        Args:
            message: Explanation.
        """
        super().__init__(401, "invalid_request_error", "invalid_api_key", message)


class BudgetExceeded(AccessDenied):
    """429 ``insufficient_quota``: the tenant has used its monthly budget."""

    def __init__(self, tenant: str, spent: Decimal, budget: Decimal, period: str) -> None:
        """Build the refusal.

        Args:
            tenant: Tenant name.
            spent: Spending in the period.
            budget: Budget of the period.
            period: ``YYYY-MM``.
        """
        message = f"tenant '{tenant}' reached its {period} budget (${spent:.6f} of ${budget:.6f})"
        super().__init__(429, "insufficient_quota", "insufficient_quota", message)


class RateLimited(AccessDenied):
    """429 ``rate_limit_exceeded``: the key has no request left in its bucket."""

    def __init__(self, decision: RateDecision) -> None:
        """Build the refusal.

        Args:
            decision: The refusing decision; its headers (``Retry-After``...) go to the client.
        """
        message = (
            f"rate limit of {decision.limit} requests per minute reached; "
            f"retry in {decision.retry_after_s:.1f}s"
        )
        super().__init__(429, "requests", "rate_limit_exceeded", message, decision.headers())
