import pytest
from pydantic import ValidationError

from app.domain.resilience import (
    BreakerState,
    CircuitBreaker,
    RetryPolicy,
    Target,
    backoff_delay,
    fallback_chain,
    is_retryable,
)


@pytest.mark.parametrize(
    ("status", "expected"),
    [(408, True), (425, True), (429, True), (500, True), (502, True), (504, True), (599, True)],
)
def test_retryable_statuses(status, expected):
    assert is_retryable(status) is expected


@pytest.mark.parametrize("status", [200, 400, 401, 403, 404, 409, 413, 422, 600])
def test_client_errors_and_successes_are_not_retryable(status):
    assert is_retryable(status) is False


POLICY = RetryPolicy(max_attempts=3, base_delay_s=0.5, max_delay_s=4.0, budget_s=10)


@pytest.mark.parametrize(("retry", "cap"), [(1, 0.5), (2, 1.0), (3, 2.0), (4, 4.0), (10, 4.0)])
def test_backoff_is_full_jitter_under_an_exponential_cap(retry, cap):
    assert backoff_delay(retry, POLICY, rand=lambda: 0.0) == 0.0
    assert backoff_delay(retry, POLICY, rand=lambda: 0.5) == pytest.approx(cap / 2)
    assert backoff_delay(retry, POLICY, rand=lambda: 0.999999) < cap


def test_retry_after_wins_when_it_fits_and_aborts_when_too_long():
    assert backoff_delay(1, POLICY, rand=lambda: 0.9, retry_after_s=3.0) == 3.0
    assert backoff_delay(1, POLICY, rand=lambda: 0.9, retry_after_s=-1.0) == 0.0
    assert backoff_delay(1, POLICY, rand=lambda: 0.9, retry_after_s=60.0) is None


def test_policy_validation():
    with pytest.raises(ValidationError):
        RetryPolicy(max_attempts=0)


def test_breaker_opens_after_consecutive_failures_only():
    b = CircuitBreaker(failure_threshold=3, cooldown_s=10, probes=1)

    b.record_failure(0)
    b.record_failure(0)
    b.record_success()  # resets the streak
    b.record_failure(1)
    b.record_failure(1)
    assert b.state(1) is BreakerState.CLOSED
    b.record_failure(2)

    assert b.state(2) is BreakerState.OPEN
    assert b.allow(5) is False


def test_breaker_half_opens_after_cooldown_and_limits_probes():
    b = CircuitBreaker(failure_threshold=1, cooldown_s=10, probes=2)
    b.record_failure(0)

    assert b.allow(9.9) is False
    assert b.state(10) is BreakerState.HALF_OPEN
    assert b.allow(10) is True
    assert b.allow(10) is True
    assert b.allow(10) is False


def test_half_open_success_closes_failure_reopens():
    b = CircuitBreaker(failure_threshold=1, cooldown_s=10, probes=1)
    b.record_failure(0)
    assert b.allow(10)
    b.record_failure(10)
    assert b.state(15) is BreakerState.OPEN
    assert b.allow(19) is False

    assert b.allow(20)
    b.record_success()
    assert b.state(20) is BreakerState.CLOSED
    assert b.allow(20)


@pytest.mark.parametrize("kwargs", [{"failure_threshold": 0}, {"cooldown_s": -1}, {"probes": 0}])
def test_breaker_rejects_bad_settings(kwargs):
    with pytest.raises(ValueError):
        CircuitBreaker(**kwargs)


def test_target_parse_splits_on_first_colon_only():
    t = Target.parse("openrouter:openai/gpt-oss-120b:free")

    assert (t.provider, t.model) == ("openrouter", "openai/gpt-oss-120b:free")
    assert t.key == "openrouter:openai/gpt-oss-120b:free"


@pytest.mark.parametrize("spec", ["groq", ":m", "groq:", ""])
def test_target_parse_rejects_malformed(spec):
    with pytest.raises(ValueError):
        Target.parse(spec)


def test_fallback_chain_starts_with_primary_and_drops_duplicates():
    fallbacks = {"big": ["groq:small", "other:big", "groq:big", "groq:small"]}

    chain = fallback_chain("groq", "big", fallbacks)

    assert [t.key for t in chain] == ["groq:big", "groq:small", "other:big"]
    assert [t.key for t in fallback_chain("groq", "unknown", fallbacks)] == ["groq:unknown"]
