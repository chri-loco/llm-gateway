import pytest

from app.domain.ratelimit import BucketState, RateDecision, take_token


def test_new_bucket_starts_full():
    decision, state = take_token(None, now=100.0, rpm=60)

    assert decision.allowed and decision.remaining == 59
    assert state == BucketState(tokens=59.0, updated_at=100.0)


def test_empty_bucket_refuses_with_time_to_next_token():
    state = BucketState(tokens=0.25, updated_at=10.0)

    decision, new = take_token(state, now=10.0, rpm=60)  # 1 token / s

    assert not decision.allowed
    assert decision.retry_after_s == pytest.approx(0.75)
    assert new.tokens == pytest.approx(0.25)


def test_refill_is_continuous_and_capped():
    state = BucketState(tokens=0.0, updated_at=0.0)

    half, _ = take_token(state, now=0.5, rpm=60)
    full, after = take_token(state, now=3600.0, rpm=60)

    assert not half.allowed
    assert full.allowed and after.tokens == pytest.approx(59.0)


def test_clock_going_backwards_does_not_refill():
    decision, _ = take_token(BucketState(tokens=0.0, updated_at=10.0), now=5.0, rpm=60)

    assert not decision.allowed


def test_burst_of_capacity_then_refusal():
    state = None
    results = []
    for _ in range(4):
        decision, state = take_token(state, now=0.0, rpm=3)
        results.append(decision.allowed)

    assert results == [True, True, True, False]


def test_headers():
    ok = RateDecision(allowed=True, limit=60, remaining=12)
    refused = RateDecision(allowed=False, limit=60, remaining=0, retry_after_s=0.2)

    assert ok.headers() == {
        "x-ratelimit-limit-requests": "60",
        "x-ratelimit-remaining-requests": "12",
    }
    assert refused.headers()["Retry-After"] == "1"
    assert (
        RateDecision(allowed=False, limit=1, remaining=0, retry_after_s=2.1).headers()[
            "Retry-After"
        ]
        == "3"
    )
