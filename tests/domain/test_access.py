from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.access import (
    AccessDenied,
    ApiKey,
    AuthUnavailable,
    BudgetExceeded,
    InvalidKey,
    Principal,
    RateLimited,
    Tenant,
    bearer_token,
    display_prefix,
    hash_key,
    month_bounds,
    month_period,
    new_api_key,
)
from app.domain.ratelimit import RateDecision

NOW = datetime(2026, 12, 10, tzinfo=UTC)


def test_keys_are_prefixed_hashed_and_displayed_partially():
    key = new_api_key(lambda: "R" * 43)

    assert key == "llmgw_" + "R" * 43
    assert hash_key(key) == hash_key(key)
    assert len(hash_key(key)) == 64
    assert hash_key(key) != hash_key(key + "x")
    assert display_prefix(key) == "llmgw_RRRRRR"


@pytest.mark.parametrize(
    ("header", "token"),
    [
        ("Bearer abc", "abc"),
        ("bearer   abc  ", "abc"),
        (None, None),
        ("", None),
        ("Basic abc", None),
        ("Bearer", None),
        ("Bearer ", None),
    ],
)
def test_bearer_token(header, token):
    assert bearer_token(header) == token


def test_month_period():
    assert month_period(NOW) == "2026-12"
    assert month_period(datetime(2027, 1, 1, tzinfo=UTC)) == "2027-01"


def test_api_key_active_until_revoked():
    key = ApiKey(id=1, tenant="t", name="n", prefix="llmgw_x", created_at=NOW)

    assert key.active
    assert not key.model_copy(update={"revoked_at": NOW}).active


def test_models_validate():
    with pytest.raises(ValueError):
        Tenant(name="")
    with pytest.raises(ValueError):
        Tenant(name="t", monthly_budget_usd=Decimal("-1"))
    p = Principal(key_id=1, key_prefix="llmgw_x", tenant="t", rpm_limit=60)
    assert p.monthly_budget_usd is None


def test_refusals_are_openai_shaped():
    denied = InvalidKey()
    assert (denied.status_code, denied.code) == (401, "invalid_api_key")
    assert isinstance(denied, AccessDenied)
    assert denied.headers == {}

    over = BudgetExceeded("team", Decimal("10.5"), Decimal("10"), "2026-12")
    assert (over.status_code, over.error_type, over.code) == (
        429,
        "insufficient_quota",
        "insufficient_quota",
    )
    assert "$10.500000 of $10.000000" in over.message

    limited = RateLimited(RateDecision(allowed=False, limit=5, remaining=0, retry_after_s=3.2))
    assert (limited.status_code, limited.error_type, limited.code) == (
        429,
        "requests",
        "rate_limit_exceeded",
    )
    assert limited.headers["Retry-After"] == "4"
    assert AuthUnavailable().status_code == 503


def test_month_bounds():
    assert month_bounds("2026-12") == (
        datetime(2026, 12, 1, tzinfo=UTC),
        datetime(2027, 1, 1, tzinfo=UTC),
    )
    assert month_bounds("2026-02")[1] == datetime(2026, 3, 1, tzinfo=UTC)
    with pytest.raises(ValueError):
        month_bounds("2026-13")
